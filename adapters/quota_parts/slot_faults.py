"""Per-slot cooldown book for model unavailability, separate from shared rate limits."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.quota_parts.admission_policy import is_billing_exhaustion_error
from adapters.quota_parts.buckets import safe_bucket_token
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

_HTTP_TOO_MANY_REQUESTS = 429
_HTTP_SERVICE_UNAVAILABLE = 503
_HTTP_SERVER_ERROR_MIN = 500
_MIN_POOL_PIPE_PARTS = 2
_SLOT_FAULT_IDS = frozenset({"model_unavailable", "endpoint_unreachable", "provider_timeout"})
_CATALOG_UPSTREAM_CACHE: dict[str, str] | None = None


def pool_key_provider(pool_key: str) -> str:
    """Extract lowercase provider token from legacy ``provider:pool`` or ``pool|provider|...``."""
    cleaned = pool_key.strip().lower()
    if cleaned.startswith("pool|"):
        parts = cleaned.split("|")
        return parts[1].strip() if len(parts) >= _MIN_POOL_PIPE_PARTS else ""
    return cleaned.split(":", 1)[0].strip() if ":" in cleaned else ""


def prune_legacy_per_model_pools(raw_pools: Any) -> dict[str, Any]:
    """Drop stale persisted pools belonging to ``per_model`` or ``unlimited`` providers."""
    if not isinstance(raw_pools, Mapping):
        return {}
    from adapters.quota_engine.compat_bridge import is_provider_per_model  # noqa: PLC0415

    return {
        str(k): v
        for k, v in raw_pools.items()
        if not ((prov := pool_key_provider(str(k))) and is_provider_per_model(prov))
    }


def catalog_slot_upstream_model(slot_id: str) -> str | None:
    """Return the live catalog base ``upstream_model`` for ``slot_id`` when declared."""
    global _CATALOG_UPSTREAM_CACHE  # noqa: PLW0603
    if _CATALOG_UPSTREAM_CACHE is None:
        loaded, err = load_catalog_payload(Path("catalogs/models.json"))
        mapping: dict[str, str] = {}
        raw = loaded.get("models") if err is None and isinstance(loaded, Mapping) else None
        if isinstance(raw, Sequence) and not isinstance(raw, str | bytes):
            for entry in raw:
                if not isinstance(entry, Mapping):
                    continue
                up = str(entry.get("upstream_model") or "").strip()
                mid = str(entry.get("model_id") or "").strip()
                if mid and up:
                    mapping[mid] = up
                    for alias in entry.get("legacy_slot_ids") or ():
                        if a := str(alias or "").strip():
                            mapping.setdefault(a, up)
        _CATALOG_UPSTREAM_CACHE = mapping
    return _CATALOG_UPSTREAM_CACHE.get(slot_id.strip())


def resolve_fault_slot_id(request: Any) -> str:
    """Scope slot-level faults to ``<model_id>@<effective_model>`` for variant overrides."""
    slot_id = str(getattr(request, "model_id", "") or "").strip()
    eff_up = str(getattr(request, "effective_model_name", "") or "").strip()
    raw_base = getattr(request, "base_upstream_model", None)
    base_up = raw_base.strip() if isinstance(raw_base, str) and raw_base.strip() else None
    if base_up is None and slot_id and eff_up and eff_up != slot_id:
        base_up = catalog_slot_upstream_model(slot_id)
    if slot_id and eff_up and base_up and eff_up != base_up:
        return f"{slot_id}@{eff_up}"
    return slot_id


def pressure_scope(
    status_code: int | None, failure_id: str, *, detail: str | None = None
) -> str | None:
    """Return ``shared`` for key-level 429s, ``slot`` for outages, and None for billing."""
    if failure_id == "billing_required" or is_billing_exhaustion_error(detail):
        return None
    if failure_id == "rate_limit_exceeded" or status_code == _HTTP_TOO_MANY_REQUESTS:
        return "shared"
    if failure_id == "provider_timeout" or status_code == _HTTP_SERVICE_UNAVAILABLE:
        return "slot"
    if failure_id in _SLOT_FAULT_IDS and (
        status_code is None or status_code >= _HTTP_SERVER_ERROR_MIN
    ):
        return "slot"
    return None


def slot_fault_key(bucket_key: str, slot_id: str) -> str:
    """Return a redacted fault key for one slot inside a shared provider bucket."""
    token = safe_bucket_token(slot_id.strip() or "unspecified-slot")
    return f"{bucket_key}|{token}"


@dataclass
class SlotCooldown:
    """Durable cooldown for one slot fault key."""

    cooldown_until: float = 0.0
    pressure_count: int = 0


class SlotFaultBook:
    """In-memory slot cooldowns persisted beside shared bucket state."""

    def __init__(self) -> None:
        self._items: dict[str, SlotCooldown] = {}

    def note(self, bucket_key: str, slot_id: str, until: float) -> None:
        """Open or extend the cooldown for ``slot_id`` inside ``bucket_key``."""
        key = slot_fault_key(bucket_key, slot_id)
        item = self._items.get(key, SlotCooldown())
        item.cooldown_until = max(item.cooldown_until, until)
        item.pressure_count += 1
        self._items[key] = item

    def delay(self, bucket_key: str, slot_id: str | None, now: float) -> float:
        """Return remaining cooldown seconds for ``slot_id``, or zero for siblings."""
        if not slot_id or not slot_id.strip():
            return 0.0
        item = self._items.get(slot_fault_key(bucket_key, slot_id))
        if item is None:
            return 0.0
        return max(0.0, item.cooldown_until - now)

    def snapshot(self, now: float) -> list[dict[str, Any]]:
        """Return public remaining cooldowns sorted by fault key."""
        rows: list[dict[str, Any]] = []
        for key, item in sorted(self._items.items()):
            rows.append(
                {
                    "fault_key": key,
                    "cooldown_seconds": round(max(0.0, item.cooldown_until - now), 3),
                    "pressure_count": item.pressure_count,
                }
            )
        return rows

    def export_state(self) -> dict[str, dict[str, Any]]:
        """Return the durable slot-cooldown document."""
        return {
            key: {
                "cooldown_until": item.cooldown_until,
                "pressure_count": item.pressure_count,
            }
            for key, item in self._items.items()
        }

    def load_state(self, raw: object) -> None:
        """Replace in-memory cooldowns from a stored document."""
        self._items.clear()
        if not isinstance(raw, Mapping):
            return
        for key, value in raw.items():
            if not isinstance(value, Mapping):
                continue
            self._items[str(key)] = SlotCooldown(
                cooldown_until=_stored_float(value.get("cooldown_until")),
                pressure_count=max(0, _stored_int(value.get("pressure_count"))),
            )


def _stored_float(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    return float(value)


def _stored_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def slot_cooldown_lookup_keys(
    slot: Mapping[str, Any],
    *,
    secret_ref_override: str | None = None,
    endpoint_url_override: str | None = None,
    upstream_model_override: str | None = None,
) -> tuple[str, str | None, str] | None:
    """Resolve ``(bucket_key, pool_key, fault_slot_id)`` for cloud cooldown inspection."""
    from adapters.quota_parts.buckets import (  # noqa: PLC0415
        derive_bucket_key,
        is_loopback_endpoint,
        resolve_governor_pool_key,
    )

    ep = (
        (endpoint_url_override or "").strip() or str(slot.get("endpoint_url") or "").strip() or None
    )
    if is_loopback_endpoint(ep):
        return None
    sec = (secret_ref_override or "").strip() or str(slot.get("secret_ref") or "").strip() or None
    prov = str(slot.get("provider") or "").strip()
    raw_bk = str(slot.get("quota_bucket_key") or "").strip() or None
    raw_pk = str(slot.get("quota_pool_key") or "").strip() or None
    bk = derive_bucket_key(provider=prov, endpoint_url=ep, secret_ref=sec, quota_bucket_key=raw_bk)
    pk = resolve_governor_pool_key(
        provider=prov, endpoint_url=ep, secret_ref=sec, quota_pool_key=raw_pk
    )
    sid = str(slot.get("model_id") or "").strip()
    base_up = str(slot.get("upstream_model") or "").strip()
    up_ovr = str(upstream_model_override or "").strip()
    fault_sid = f"{sid}@{up_ovr}" if sid and up_ovr and up_ovr != base_up else sid
    return bk, pk, fault_sid


def evaluate_cloud_admission_gates(  # noqa: PLR0913
    slot_entry: Mapping[str, Any],
    ident: Mapping[str, Any],
    *,
    governor: Any,
    leases: Any,
    policy: Any,
    quota_engine: Any,
    now: float,
    timeout_s: float | None,
    conc: int,
) -> Any:
    """Evaluate UnifiedQuotaEngine first, then in-process governor backoff and re-probe gates."""
    from adapters.quota_parts.admission_state import reprobe_keys_for_identity  # noqa: PLC0415
    from adapters.quota_parts.admission_types import (  # noqa: PLC0415
        AdmissionDecision,
        check_reprobe_gate,
        inspect_cloud_admission,
    )
    from adapters.quota_parts.headers import DAILY_QUOTA_CAP_SCOPE  # noqa: PLC0415

    if quota_engine is not None:
        qdec = quota_engine.check_admission(
            slot_entry, upstream_model=ident["upstream_model"], now=now
        )
        if not qdec.admitted:
            qkey = f"{qdec.provider}:{qdec.upstream_model}:{qdec.blocking_window or 'quota'}"
            return AdmissionDecision(
                False,
                qdec.reason,
                qdec.blocking_scope or "model",
                round(qdec.retry_after_seconds, 3),
                qkey,
                "quota_engine",
                False,
                None,
                timeout_s,
                0,
            )
    rem, ckey, scope, qsrc = inspect_cloud_admission(
        governor, leases, ident, policy=policy, daily_scope=DAILY_QUOTA_CAP_SCOPE
    )
    if quota_engine is not None and scope != "slot_timeout":
        rem, ckey, scope = 0.0, "", ""
    if policy.hard_cooldown_gate and rem > 0.0:
        reason = "slot_timeout_cooling" if scope == "slot_timeout" else "pool_cooling"
        return AdmissionDecision(
            False, reason, scope or "pool", round(rem, 3), ckey, qsrc, False, None, timeout_s, 0
        )
    for cand_key in reprobe_keys_for_identity(ident):
        if dec := check_reprobe_gate(
            leases,
            cand_key,
            max_in_flight=policy.reprobe_max_in_flight,
            qsrc=qsrc,
            timeout_s=timeout_s,
            conc=conc,
        ):
            return dec
    return AdmissionDecision(True, "admitted", "none", 0.0, "", qsrc, False, None, timeout_s, conc)
