"""Per-slot cooldown book for model unavailability, separate from shared rate limits."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from adapters.quota_parts.admission_policy import is_billing_exhaustion_error
from adapters.quota_parts.buckets import safe_bucket_token

_HTTP_TOO_MANY_REQUESTS = 429
_HTTP_SERVICE_UNAVAILABLE = 503
_HTTP_SERVER_ERROR_MIN = 500
_SLOT_FAULT_IDS = frozenset({"model_unavailable", "endpoint_unreachable", "provider_timeout"})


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
    """Evaluate governor cooldown, unified quota engine, and single-flight re-probe gates."""
    from adapters.quota_parts.admission_state import reprobe_keys_for_identity  # noqa: PLC0415
    from adapters.quota_parts.admission_types import (  # noqa: PLC0415
        AdmissionDecision,
        check_reprobe_gate,
        inspect_cloud_admission,
    )
    from adapters.quota_parts.headers import DAILY_QUOTA_CAP_SCOPE  # noqa: PLC0415

    rem, ckey, scope, qsrc = inspect_cloud_admission(
        governor, leases, ident, policy=policy, daily_scope=DAILY_QUOTA_CAP_SCOPE
    )
    if policy.hard_cooldown_gate and rem > 0.0:
        reason = "slot_timeout_cooling" if scope == "slot_timeout" else "pool_cooling"
        return AdmissionDecision(
            False, reason, scope or "pool", round(rem, 3), ckey, qsrc, False, None, timeout_s, 0
        )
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
