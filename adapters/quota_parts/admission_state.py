"""Governor pair inspection, telemetry seeding parsers, dynamic timeout backoff, and decay."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from adapters.quota_parts.admission_policy import AdmissionPolicy, load_admission_policy
from adapters.quota_parts.cooldown_decay import decay_pair_cooldowns
from adapters.quota_parts.headroom import compute_cooldown_detail
from adapters.quota_parts.slot_faults import slot_fault_key

_MS_PER_SECOND = 1000.0
_PAIR_KEY_LEN = 2
_P50_LATENCY_KEYS: tuple[str, ...] = (
    "warm_p50_ms",
    "median_latency_ms",
    "p50_latency_ms",
    "latency_ms",
)
_P95_LATENCY_KEYS: tuple[str, ...] = ("p95_latency_ms", *_P50_LATENCY_KEYS)


def positive_ms(value: Any) -> float | None:
    """Return positive float milliseconds or None."""
    if isinstance(value, bool) or not isinstance(value, int | float) or float(value) <= 0.0:
        return None
    return float(value)


def _first_positive_ms(row: Mapping[str, Any], keys: tuple[str, ...]) -> float | None:
    for key in keys:
        if (val := positive_ms(row.get(key))) is not None:
            return val
    return None


def extract_row_p50_p95(row: Any) -> tuple[float | None, float | None]:
    """Extract ``(p50_ms, p95_ms)`` from a raw number or telemetry row mapping."""
    if (direct := positive_ms(row)) is not None:
        return direct, direct
    if not isinstance(row, Mapping):
        return None, None
    p50 = _first_positive_ms(row, _P50_LATENCY_KEYS)
    p95 = _first_positive_ms(row, _P95_LATENCY_KEYS)
    return (p50 if p50 is not None else p95), (p95 if p95 is not None else p50)


def normalize_telemetry_key(raw_key: str) -> str:
    """Normalize ``slot[model]`` labels into ``slot@model`` fault keys."""
    clean = raw_key.strip()
    if "[" in clean and clean.endswith("]"):
        base, rest = clean.split("[", 1)
        up = rest[:-1].strip()
        if base.strip() and up:
            return f"{base.strip()}@{up}"
    return clean


def base_slot_of(key: str) -> str:
    """Return base slot identifier ahead of any ``@upstream`` variant qualifier."""
    clean = key.strip()
    return clean.split("@", 1)[0].strip() if "@" in clean else clean


def iter_telemetry_seed_entries(raw: Any) -> list[tuple[str, float, float | None]]:
    """Yield ``(key, p50_ms, p95_ms)`` baseline entries from warehouse or feedback maps."""
    if not isinstance(raw, Mapping):
        return []
    entries: list[tuple[str, float, float | None]] = []
    for key, val in raw.items():
        if isinstance(key, tuple) and len(key) == _PAIR_KEY_LEN:
            sid, up = str(key[0] or "").strip(), str(key[1] or "").strip()
            p50, p95 = extract_row_p50_p95(val)
            if sid and up and p50 is not None:
                entries.append((f"{sid}@{up}", p50, p95))
            continue
        sid = str(key or "").strip()
        if not sid:
            continue
        p50, p95 = extract_row_p50_p95(val)
        if p50 is not None:
            entries.append((sid, p50, p95))
        if isinstance(val, Mapping) and isinstance(val.get("by_upstream"), Mapping):
            for up_k, up_v in val["by_upstream"].items():
                up_clean = str(up_k or "").strip()
                up_p50, up_p95 = extract_row_p50_p95(up_v)
                if up_clean and up_p50 is not None:
                    entries.append((f"{sid}@{up_clean}", up_p50, up_p95))
    return entries


def compute_dynamic_timeout_backoff_seconds(
    *,
    timeout_streak: int,
    observed_p50_ms: float | None = None,
    timeout_rate: float = 0.0,
    concurrency_reduced: bool = False,
    policy: AdmissionPolicy | None = None,
) -> float:
    """Compute latency-scaled timeout backoff seconds; zero on an isolated 1st timeout."""
    pol = policy or load_admission_policy()
    streak = max(0, int(timeout_streak))
    min_streak = max(1, int(pol.timeout_backoff_min_streak))
    rate_triggered = (
        bool(concurrency_reduced)
        and streak >= 1
        and float(timeout_rate) >= pol.timeout_rate_degrade_threshold
    )
    if streak < min_streak and not rate_triggered:
        return 0.0
    p50_ms = positive_ms(observed_p50_ms)
    base_s = (
        max(1.0, (p50_ms / _MS_PER_SECOND) * 0.5)
        if p50_ms is not None
        else max(0.1, pol.min_adaptive_timeout_seconds * 0.1)
    )
    exp_power = min(max(0, streak - min_streak), 4)
    ceiling = max(1.0, float(pol.max_timeout_backoff_seconds))
    return round(min(ceiling, base_s * (2**exp_power)), 3)


def reprobe_keys_for_identity(ident: Mapping[str, Any]) -> tuple[str, ...]:
    """Return canonical pool (when active), bucket, and slot-fault re-probe keys for ``ident``."""
    gov_pool = ident["governor_pool_key"] if "governor_pool_key" in ident else ident.get("pool_key")
    keys = [str(gov_pool)] if isinstance(gov_pool, str) and gov_pool.strip() else []
    keys.extend(
        (
            str(ident["bucket_key"]),
            slot_fault_key(str(ident["bucket_key"]), str(ident["fault_slot_id"])),
        )
    )
    return tuple(keys)


def apply_governor_timeout_backoff(  # noqa: PLR0913
    governor: Any,
    leases: Any,
    slot_entry: Mapping[str, Any],
    ident: Mapping[str, Any],
    *,
    backoff_seconds: float,
) -> float:
    """Record latency-scaled slot timeout backoff on governor and arm single-flight re-probe."""
    if backoff_seconds <= 0.0 or governor is None or governor.policy is None:
        return 0.0
    fkey = str(ident["fault_slot_id"])
    obs = {
        "quota_source": "catalog_fallback",
        "pressure": True,
        "pressure_scope": "slot",
        "retry_after_seconds": float(backoff_seconds),
    }
    governor.record_slot_fault(
        ident["bucket_key"],
        fkey,
        obs,
        rpm_limit=slot_entry.get("rpm_limit"),
        tpm_limit=slot_entry.get("tpm_limit"),
    )
    if leases is not None:
        leases.mark_reprobe_pending(slot_fault_key(ident["bucket_key"], fkey))
    return float(backoff_seconds)


def decay_pair_stale_cooldowns(  # noqa: PLR0913
    bucket: Any,
    pool: Any,
    *,
    now: float,
    max_single_429_seconds: float | None = None,
    multi_429_max_lockout_seconds: float | None = None,
    daily_quota_reprobe_interval_seconds: float | None = None,
    stale_header_grace_seconds: float | None = None,
    daily_scope: str = "daily_quota_cap",
    admission_policy: AdmissionPolicy | None = None,
) -> bool:
    """Honor live provider-header waits and decay headerless 429/daily locks across bucket/pool."""
    changed, _reprobe = decay_pair_cooldowns(
        bucket,
        pool,
        now=now,
        policy=admission_policy,
        single_429_max_lockout_seconds=max_single_429_seconds,
        multi_429_max_lockout_seconds=multi_429_max_lockout_seconds,
        daily_quota_reprobe_interval_seconds=daily_quota_reprobe_interval_seconds,
        stale_header_grace_seconds=stale_header_grace_seconds,
        daily_scope=daily_scope,
    )
    return changed


def build_slot_inspection(  # noqa: PLR0913
    bucket: Any,
    pool: Any,
    slot_cool: float,
    *,
    bucket_key: str,
    pool_key: str | None,
    slot_fault_key_val: str,
    now: float,
) -> dict[str, Any]:
    """Assemble live cooldown, header provenance, and lease details for pre-dispatch admission."""
    rem, ckey, scope = compute_cooldown_detail(
        bucket,
        pool,
        slot_cool,
        bucket_key=bucket_key,
        pool_key=pool_key,
        slot_fault_key_val=slot_fault_key_val,
        now=now,
    )
    src_obj = pool if pool is not None and pool.quota_source == "provider_header" else bucket
    qsrc = str(getattr(src_obj, "quota_source", "") or "catalog_fallback")
    return {
        "remaining_seconds": rem,
        "cooling_key": ckey,
        "scope": scope,
        "quota_source": qsrc,
        "consecutive_pressure": max(
            int(getattr(bucket, "consecutive_pressure", 0) or 0),
            int(getattr(pool, "consecutive_pressure", 0) or 0),
        ),
        "remaining_requests": getattr(src_obj, "remaining_requests", None),
        "remaining_tokens": getattr(src_obj, "remaining_tokens", None),
        "in_flight": max(
            int(getattr(bucket, "in_flight", 0) or 0),
            int(getattr(pool, "in_flight", 0) or 0),
        ),
    }


def inspect_and_decay_admission(  # noqa: PLR0913
    bucket: Any,
    pool: Any,
    slot_cool: float,
    *,
    bucket_key: str,
    pool_key: str | None,
    slot_fault_key_val: str,
    now: float,
    max_single_429_seconds: float | None = None,
    multi_429_max_lockout_seconds: float | None = None,
    daily_quota_reprobe_interval_seconds: float | None = None,
    stale_header_grace_seconds: float | None = None,
    daily_scope: str = "daily_quota_cap",
    admission_policy: AdmissionPolicy | None = None,
) -> tuple[dict[str, Any], bool]:
    """Honor live provider-header waits, decay headerless locks, and build admission state."""
    changed, expired_pressure = decay_pair_cooldowns(
        bucket,
        pool,
        now=now,
        policy=admission_policy,
        single_429_max_lockout_seconds=max_single_429_seconds,
        multi_429_max_lockout_seconds=multi_429_max_lockout_seconds,
        daily_quota_reprobe_interval_seconds=daily_quota_reprobe_interval_seconds,
        stale_header_grace_seconds=stale_header_grace_seconds,
        daily_scope=daily_scope,
    )
    detail = build_slot_inspection(
        bucket,
        pool,
        slot_cool,
        bucket_key=bucket_key,
        pool_key=pool_key,
        slot_fault_key_val=slot_fault_key_val,
        now=now,
    )
    detail["reprobe_required"] = bool(expired_pressure and detail["remaining_seconds"] <= 0.0)
    detail["reprobe_key"] = (pool_key or bucket_key) if detail["reprobe_required"] else ""
    return detail, changed


def ensure_governor_pair(  # noqa: PLR0913
    buckets: dict[str, Any],
    pools: Any,
    *,
    bucket_key: str,
    pool_key: str | None,
    policy: Any,
    now: float,
    rpm_limit: int | None,
    tpm_limit: int | None,
    daily_request_limit: int | None,
    quota_windows: Any,
    slot_id: str | None,
) -> tuple[Any, Any]:
    """Ensure both bucket and optional shared pool state exist for ``QuotaGovernor``."""
    from adapters.quota_parts.buckets import BucketState, ensure_bucket_state  # noqa: PLC0415

    if policy is None:
        return BucketState(concurrency=0), None
    bucket = ensure_bucket_state(
        buckets,
        bucket_key,
        policy=policy,
        now=now,
        rpm_limit=rpm_limit,
        tpm_limit=tpm_limit,
        daily_request_limit=daily_request_limit,
        quota_windows=quota_windows,
    )
    if not pool_key:
        return bucket, None
    pool = pools.ensure(
        pool_key,
        policy=policy,
        now=now,
        rpm_limit=rpm_limit,
        tpm_limit=tpm_limit,
        daily_request_limit=daily_request_limit,
        quota_windows=quota_windows,
        slot_id=slot_id,
    )
    return bucket, pool


def empty_admission_state() -> dict[str, Any]:
    """Return neutral admission inspection payload when governor policy is inactive."""
    return {
        "remaining_seconds": 0.0,
        "cooling_key": "",
        "scope": "",
        "quota_source": "catalog_fallback",
    }


__all__ = [
    "apply_governor_timeout_backoff",
    "base_slot_of",
    "build_slot_inspection",
    "compute_dynamic_timeout_backoff_seconds",
    "decay_pair_stale_cooldowns",
    "empty_admission_state",
    "ensure_governor_pair",
    "extract_row_p50_p95",
    "inspect_and_decay_admission",
    "iter_telemetry_seed_entries",
    "normalize_telemetry_key",
    "positive_ms",
    "reprobe_keys_for_identity",
]
