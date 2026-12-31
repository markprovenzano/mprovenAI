"""Headroom expiry and window tracker serialization for persistent quota state."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

_SECONDS_PER_MINUTE = 60
# safety-invariant: Unix epoch vs relative duration boundary (1e9 s)
_UNIX_TIMESTAMP_FLOOR = 1_000_000_000


def _pos_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _nonneg_float(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or float(value) < 0:
        return 0.0
    return float(value)


@dataclass(frozen=True)
class QuotaWindowSpec:
    """One declarative quota window (for example 60s, 18000s, or 86400s)."""

    window_seconds: int
    request_limit: int | None = None
    token_limit: int | None = None


@dataclass
class WindowUsageState:
    """Mutable usage counters for one tracked quota window."""

    window_seconds: int
    request_limit: int | None = None
    token_limit: int | None = None
    window_started: float = 0.0
    requests_used: int = 0
    tokens_used: int = 0


def resolve_headroom_reset_at(
    observation: Mapping[str, Any],
    now: float,
    *,
    default_window_seconds: float = float(_SECONDS_PER_MINUTE),
) -> float:
    """Compute UTC epoch timestamp when observed header headroom resets."""
    for key in ("reset_value", "retry_after_seconds", "reset_after_seconds"):
        val = observation.get(key)
        if isinstance(val, int | float) and not isinstance(val, bool) and float(val) >= 0.0:
            fval = float(val)
            if fval >= _UNIX_TIMESTAMP_FLOOR:
                return fval
            return now + fval if fval > 0.0 else now + default_window_seconds
    return now + default_window_seconds


def shortest_window_seconds(
    trackers: Mapping[int, WindowUsageState], default_seconds: float = float(_SECONDS_PER_MINUTE)
) -> float:
    """Return shortest configured window duration in seconds, or ``default_seconds``."""
    return float(min(trackers)) if trackers else default_seconds


def expire_stale_headroom_fields(
    state: Any,
    now: float,
    *,
    default_window_seconds: float = float(_SECONDS_PER_MINUTE),
) -> bool:
    """Clear expired persisted ``remaining_requests``/``remaining_tokens`` after rollover."""
    reset_at = _nonneg_float(getattr(state, "headroom_reset_at", 0.0))
    observed_at = _nonneg_float(getattr(state, "headroom_observed_at", 0.0))
    has_rem = (
        getattr(state, "remaining_requests", None) is not None
        or getattr(state, "remaining_tokens", None) is not None
    )
    if not has_rem and reset_at <= 0.0:
        return False
    expired = (reset_at > 0.0 and now >= reset_at) or (
        reset_at <= 0.0 and observed_at > 0.0 and (now - observed_at) >= default_window_seconds
    )
    if not expired:
        return False
    state.remaining_requests = None
    state.remaining_tokens = None
    if _nonneg_float(getattr(state, "header_reset_until", 0.0)) <= now:
        state.header_reset_until = 0.0
        state.headroom_reset_at = 0.0
    if (
        _nonneg_float(getattr(state, "cooldown_until", 0.0)) <= now
        and int(getattr(state, "consecutive_pressure", 0) or 0) == 0
    ):
        state.min_interval_seconds = 0.0
    return True


def is_persisted_headroom_fresh(
    row: Mapping[str, Any],
    now: float,
    *,
    default_window_seconds: float = float(_SECONDS_PER_MINUTE),
) -> bool:
    """Return True when persisted headroom fields in ``row`` have not yet rolled over."""
    reset_at = _nonneg_float(row.get("headroom_reset_at"))
    if reset_at > 0.0:
        return now < reset_at
    observed_at = _nonneg_float(row.get("headroom_observed_at"))
    if observed_at > 0.0:
        return (now - observed_at) < default_window_seconds
    return True


def serialize_window_trackers(trackers: Mapping[int, WindowUsageState]) -> list[dict[str, Any]]:
    """Serialize tracked window states for atomic ``quota_state.json`` persistence."""
    return [
        {
            "window_seconds": st.window_seconds,
            "request_limit": st.request_limit,
            "token_limit": st.token_limit,
            "window_started": st.window_started,
            "requests_used": st.requests_used,
            "tokens_used": st.tokens_used,
        }
        for _ws, st in sorted(trackers.items())
    ]


def deserialize_window_trackers(raw: Any) -> dict[int, WindowUsageState]:
    """Rebuild tracked window states from persisted JSON list."""
    out: dict[int, WindowUsageState] = {}
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return out
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        ws = _pos_int(item.get("window_seconds"))
        if ws is None:
            continue
        out[ws] = WindowUsageState(
            window_seconds=ws,
            request_limit=_pos_int(item.get("request_limit")),
            token_limit=_pos_int(item.get("token_limit")),
            window_started=_nonneg_float(item.get("window_started")),
            requests_used=max(0, int(item.get("requests_used") or 0)),
            tokens_used=max(0, int(item.get("tokens_used") or 0)),
        )
    return out


def pool_common_snapshot_fields(pool: Any) -> dict[str, Any]:
    """Build shared serializable fields for ``PoolState`` snapshots and exports."""
    return {
        "concurrency": pool.concurrency,
        "quota_source": pool.quota_source,
        "effective_rpm_limit": pool.effective_rpm_limit,
        "effective_tpm_limit": pool.effective_tpm_limit,
        "effective_daily_limit": pool.effective_daily_limit,
        "min_interval_seconds": pool.min_interval_seconds,
        "observed_rpm_ceiling": pool.observed_rpm_ceiling,
        "remaining_requests": pool.remaining_requests,
        "remaining_tokens": pool.remaining_tokens,
        "headroom_observed_at": pool.headroom_observed_at,
        "headroom_reset_at": pool.headroom_reset_at,
        "windows": serialize_window_trackers(pool.windows),
        "member_slots": sorted(pool.member_slots),
        "success_count": pool.success_count,
        "pressure_count": pool.pressure_count,
        "consecutive_pressure": pool.consecutive_pressure,
        "quota_cap_scope": pool.quota_cap_scope,
    }


def tighter_limit(existing: int | None, incoming: int | None) -> int | None:
    """Return the smaller positive integer limit across ``existing`` and ``incoming``."""
    valid_in = (
        incoming
        if isinstance(incoming, int) and not isinstance(incoming, bool) and incoming > 0
        else None
    )
    if valid_in is None:
        return existing
    return valid_in if (existing is None or existing <= 0) else min(existing, valid_in)


def active_pool_rpm_cap(pool: Any) -> int | None:
    """Return tightest active RPM ceiling across effective and learned pool ceilings."""
    cands = [v for v in (pool.effective_rpm_limit, pool.observed_rpm_ceiling) if v and v > 0]
    return min(cands) if cands else None


def compute_cooldown_detail(  # noqa: PLR0913
    bucket: Any,
    pool: Any,
    slot_cool: float,
    *,
    bucket_key: str,
    pool_key: str | None,
    slot_fault_key_val: str,
    now: float,
) -> tuple[float, str, str]:
    """Compute ``(remaining_seconds, key, scope)`` separating pool 429 from slot timeouts."""
    b_cool = (
        max(0.0, bucket.cooldown_until - now, bucket.header_reset_until - now) if bucket else 0.0
    )
    p_cool = max(0.0, pool.cooldown_until - now, pool.header_reset_until - now) if pool else 0.0
    shared = max(b_cool, p_cool)
    if shared >= slot_cool and shared > 0.0:
        return round(shared, 3), pool_key or bucket_key, "pool"
    if slot_cool > 0.0:
        return round(slot_cool, 3), slot_fault_key_val, "slot_timeout"
    return 0.0, "", ""


def reserve_or_delay_permit(  # noqa: PLR0913
    bucket: Any,
    pool: Any,
    *,
    now: float,
    bucket_delay: float,
    pool_delay: float,
    extra_delay: float,
    can_reserve_pool: bool,
    trickle_enabled: bool,
) -> float | None:
    """Reserve bucket/pool permits or return the wait delay (0.0 for concurrency saturation)."""
    delay = max(
        0.0,
        bucket.cooldown_until - now,
        bucket.header_reset_until - now,
        bucket_delay,
        pool_delay,
        extra_delay,
    )
    if delay > 0:
        return delay
    if bucket.concurrency <= 0 or bucket.in_flight >= bucket.concurrency:
        return 0.0
    if pool is not None and not can_reserve_pool:
        return 0.0
    bucket.in_flight += 1
    if trickle_enabled and bucket.min_interval_seconds > 0.0:
        bucket.next_permit_at = now + bucket.min_interval_seconds
    if pool is not None:
        pool.in_flight += 1
        if trickle_enabled and pool.min_interval_seconds > 0.0:
            pool.next_permit_at = now + pool.min_interval_seconds
    return None


def apply_aimd_concurrency_drop(bucket: Any, pool: Any, policy: Any) -> None:
    """Decrease in-memory AIMD concurrency only; cooldown authority stays in quota engine."""
    factor, floor = policy.multiplicative_decrease_factor, policy.min_concurrency
    bucket.concurrency = max(floor, int(bucket.concurrency * factor))
    if pool is not None:
        pool.concurrency = max(floor, int(pool.concurrency * factor))


__all__ = [
    "QuotaWindowSpec",
    "WindowUsageState",
    "active_pool_rpm_cap",
    "apply_aimd_concurrency_drop",
    "compute_cooldown_detail",
    "deserialize_window_trackers",
    "expire_stale_headroom_fields",
    "is_persisted_headroom_fresh",
    "pool_common_snapshot_fields",
    "reserve_or_delay_permit",
    "resolve_headroom_reset_at",
    "serialize_window_trackers",
    "shortest_window_seconds",
    "tighter_limit",
]
