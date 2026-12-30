"""Admission decision types, slot identity derivation, and variant-scoped quarantine book."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from adapters.quota_parts.buckets import (
    derive_bucket_key,
    derive_pool_key,
    endpoint_host,
    is_loopback_endpoint,
    resolve_governor_pool_key,
)


@dataclass(frozen=True)
class AdmissionDecision:
    """Outcome of one pre-dispatch admission check."""

    admitted: bool
    reason: str
    scope: str
    remaining_seconds: float = 0.0
    cooling_key: str = ""
    quota_source: str = "catalog_fallback"
    is_reprobe: bool = False
    vram_resident: bool | None = None
    recommended_timeout_seconds: float | None = None
    recommended_concurrency: int | None = None


@dataclass
class VariantQuarantine:
    """Variant-scoped quarantine keyed strictly on ``(provider, upstream_model)``."""

    provider: str
    upstream_model: str
    reason: str
    fault_class: str
    expires_at: float


def opt_str(value: Any) -> str | None:
    """Return stripped non-empty string or None."""
    return value.strip() if isinstance(value, str) and value.strip() else None


def variant_key(provider: str, upstream_model: str) -> tuple[str, str]:
    """Return canonical lowercase ``(provider, upstream_model)`` isolation key."""
    return (provider.strip().lower(), upstream_model.strip().lower())


def slot_identity(
    slot_entry: Mapping[str, Any],
    *,
    upstream_model: str | None = None,
    secret_ref_override: str | None = None,
    endpoint_url_override: str | None = None,
) -> dict[str, Any]:
    """Derive canonical slot, provider, host, bucket, pool, and local-runtime identity."""
    slot_id = str(slot_entry.get("model_id") or "").strip()
    provider = str(slot_entry.get("provider") or "").strip()
    endpoint = opt_str(endpoint_url_override) or opt_str(slot_entry.get("endpoint_url"))
    secret = opt_str(secret_ref_override) or opt_str(slot_entry.get("secret_ref"))
    base_upstream = opt_str(slot_entry.get("upstream_model")) or ""
    upstream = opt_str(upstream_model) or base_upstream
    fault_slot_id = (
        f"{slot_id}@{upstream}" if slot_id and upstream and upstream != base_upstream else slot_id
    )
    bucket_key = derive_bucket_key(
        provider=provider,
        endpoint_url=endpoint,
        secret_ref=secret,
        quota_bucket_key=opt_str(slot_entry.get("quota_bucket_key")),
    )
    explicit_pool = opt_str(slot_entry.get("quota_pool_key"))
    pool_key = derive_pool_key(
        provider=provider, endpoint_url=endpoint, secret_ref=secret, quota_pool_key=explicit_pool
    )
    gov_pool_key = resolve_governor_pool_key(
        provider=provider, endpoint_url=endpoint, secret_ref=secret, quota_pool_key=explicit_pool
    )
    is_local = str(slot_entry.get("privacy_tier") or "").strip() == "local_only" or (
        bool(endpoint) and is_loopback_endpoint(endpoint)
    )
    return {
        "slot_id": slot_id,
        "fault_slot_id": fault_slot_id,
        "provider": provider,
        "endpoint_url": endpoint,
        "host": endpoint_host(endpoint),
        "secret_ref": secret,
        "upstream_model": upstream,
        "bucket_key": bucket_key,
        "pool_key": pool_key,
        "governor_pool_key": gov_pool_key,
        "is_local": is_local,
    }


class VariantQuarantineBook:
    """Thread-safe variant quarantine isolating ``(provider, upstream_model)`` from siblings."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[tuple[str, str], VariantQuarantine] = {}

    def quarantine(  # noqa: PLR0913
        self,
        provider: str,
        upstream_model: str,
        *,
        reason: str,
        fault_class: str,
        expires_at: float,
    ) -> bool:
        """Record an active variant quarantine entry."""
        key = variant_key(provider, upstream_model)
        if not key[0] or not key[1]:
            return False
        with self._lock:
            self._items[key] = VariantQuarantine(
                provider=provider.strip(),
                upstream_model=upstream_model.strip(),
                reason=reason.strip()[:240],
                fault_class=fault_class.strip() or "UPSTREAM_MODEL_DEPRECATED",
                expires_at=float(expires_at),
            )
        return True

    def clear(self, provider: str, upstream_model: str) -> bool:
        """Remove a variant quarantine entry upon clean recovery."""
        with self._lock:
            return self._items.pop(variant_key(provider, upstream_model), None) is not None

    def check(self, provider: str, upstream_model: str, *, now: float) -> tuple[bool, str]:
        """Return ``(quarantined, fault_class)``, expiring elapsed entries automatically."""
        key = variant_key(provider, upstream_model)
        if not key[0] or not key[1]:
            return False, ""
        with self._lock:
            entry = self._items.get(key)
            if entry is None:
                return False, ""
            if now >= entry.expires_at:
                self._items.pop(key, None)
                return False, ""
            return True, entry.fault_class

    def snapshot(self, now: float) -> list[dict[str, Any]]:
        """Return sorted active variant quarantines with remaining TTL seconds."""
        with self._lock:
            items = sorted(
                self._items.values(), key=lambda item: (item.provider, item.upstream_model)
            )
        return [
            {
                "provider": item.provider,
                "upstream_model": item.upstream_model,
                "fault_class": item.fault_class,
                "remaining_seconds": round(max(0.0, item.expires_at - now), 3),
            }
            for item in items
            if item.expires_at > now
        ]


def is_tag_loaded_in_vram(model_tag: str | None, loaded_models: set[str] | None) -> bool | None:
    """Lazy wrapper checking local VRAM residency without circular transport imports."""
    if loaded_models is None or not str(model_tag or "").strip():
        return None
    from adapters.onboarding_parts.local_vram import is_model_loaded_in_vram  # noqa: PLC0415

    return is_model_loaded_in_vram(model_tag, loaded_models)


def probe_vram_tags(endpoint_url: str | None) -> set[str] | None:
    """Lazy wrapper querying Ollama ``/api/ps`` without circular transport imports."""
    from adapters.onboarding_parts.local_vram import probe_loaded_local_models  # noqa: PLC0415

    return probe_loaded_local_models(endpoint_url)


class LeaseBook:
    """Thread-safe active pool, host, and bounded re-probe lease tracker."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pool: dict[str, int] = {}
        self._host: dict[str, int] = {}
        self._reprobe_pending: set[str] = set()
        self._reprobe_active: dict[str, int] = {}

    def mark_reprobe_pending(self, key: str) -> None:
        """Record that ``key`` cooled and requires a bounded single-flight re-probe on expiry."""
        if key:
            with self._lock:
                self._reprobe_pending.add(key)

    def clear_reprobe_keys(self, *keys: str) -> None:
        """Clear pending re-probe state after a clean post-cooldown success."""
        with self._lock:
            for key in keys:
                self._reprobe_pending.discard(key)

    def reprobe_status(self, key: str, max_in_flight: int) -> str | None:
        """Return ``'admit'``, ``'busy'``, or ``None`` if ``key`` is not awaiting re-probe."""
        with self._lock:
            if key not in self._reprobe_pending:
                return None
            return "busy" if self._reprobe_active.get(key, 0) >= max_in_flight else "admit"

    def acquire(self, *, host: str, pool_key: str, is_local: bool, reprobe_key: str) -> None:
        """Increment active host, pool, and optional re-probe counters."""
        with self._lock:
            self._host[host] = self._host.get(host, 0) + 1
            if not is_local:
                self._pool[pool_key] = self._pool.get(pool_key, 0) + 1
            if reprobe_key:
                self._reprobe_active[reprobe_key] = self._reprobe_active.get(reprobe_key, 0) + 1

    def release(self, *, host: str, pool_key: str, is_local: bool, reprobe_key: str) -> None:
        """Decrement active host, pool, and optional re-probe counters."""
        with self._lock:
            self._dec(self._host, host)
            if not is_local:
                self._dec(self._pool, pool_key)
            if reprobe_key:
                self._dec(self._reprobe_active, reprobe_key)

    @staticmethod
    def _dec(counts: dict[str, int], key: str) -> None:
        nxt = counts.get(key, 0) - 1
        if nxt <= 0:
            counts.pop(key, None)
        else:
            counts[key] = nxt

    def snapshot(self) -> dict[str, Any]:
        """Return sorted snapshots of active pool/host leases and pending re-probes."""
        with self._lock:
            return {
                "active_pool_leases": dict(sorted(self._pool.items())),
                "active_host_leases": dict(sorted(self._host.items())),
                "reprobe_pending_keys": sorted(self._reprobe_pending),
            }


def _governor_pool_for_ident(ident: Mapping[str, Any]) -> str | None:
    if "governor_pool_key" in ident:
        val = ident["governor_pool_key"]
        return str(val) if isinstance(val, str) and val.strip() else None
    raw = ident.get("pool_key")
    if isinstance(raw, str) and raw.startswith("pool|"):
        return resolve_governor_pool_key(
            provider=str(ident.get("provider") or ""),
            endpoint_url=opt_str(ident.get("endpoint_url")),
            secret_ref=opt_str(ident.get("secret_ref")),
            quota_pool_key=None,
        )
    return opt_str(raw)


def inspect_cloud_admission(
    governor: Any,
    leases: LeaseBook,
    ident: Mapping[str, Any],
    *,
    policy: Any,
    daily_scope: str,
) -> tuple[float, str, str, str]:
    """Query governor cooldown state and arm pending single-flight re-probe keys."""
    if governor is None or governor.policy is None:
        return 0.0, "", "", "catalog_fallback"
    detail = governor.inspect_admission_state(
        ident["bucket_key"],
        slot_id=ident["fault_slot_id"],
        pool_key=_governor_pool_for_ident(ident),
        admission_policy=policy,
        daily_scope=daily_scope,
    )
    rem = float(detail.get("remaining_seconds") or 0.0)
    ckey = str(detail.get("cooling_key") or "")
    if rem > 0.0 and ckey:
        leases.mark_reprobe_pending(ckey)
    elif detail.get("reprobe_required") and detail.get("reprobe_key"):
        leases.mark_reprobe_pending(str(detail["reprobe_key"]))
    return (
        rem,
        ckey,
        str(detail.get("scope") or ""),
        str(detail.get("quota_source") or "catalog_fallback"),
    )


def check_reprobe_gate(  # noqa: PLR0913
    leases: LeaseBook,
    reprobe_key: str,
    *,
    max_in_flight: int,
    qsrc: str,
    timeout_s: float | None,
    conc: int,
) -> AdmissionDecision | None:
    """Enforce bounded single-flight re-probing on ``reprobe_key``."""
    status = leases.reprobe_status(reprobe_key, max_in_flight)
    if status is None:
        return None
    admitted = status != "busy"
    reason = "reprobe_admitted" if admitted else "reprobe_in_flight"
    scope = "none" if admitted else ("slot_timeout" if "|" in reprobe_key else "pool")
    limit_c = min(conc, max_in_flight) if admitted else 1
    return AdmissionDecision(
        admitted, reason, scope, 0.0, reprobe_key, qsrc, admitted, None, timeout_s, limit_c
    )


__all__ = [
    "AdmissionDecision",
    "LeaseBook",
    "VariantQuarantine",
    "VariantQuarantineBook",
    "check_reprobe_gate",
    "inspect_cloud_admission",
    "is_tag_loaded_in_vram",
    "opt_str",
    "probe_vram_tags",
    "slot_identity",
    "variant_key",
]
