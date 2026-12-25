"""Dynamic trickle spacing and concurrency math derived from headers and catalog ceilings."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from adapters.quota_parts.policy import AimdPolicy, load_active_aimd_policy

_SECONDS_PER_MINUTE = 60.0
_SECONDS_PER_ACTIVE_HOUR = 3_600.0
_LOW_REMAINING_ABSOLUTE = 2
_UNIX_TIMESTAMP_FLOOR = 1_000_000_000


def _pos_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _nonneg_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def active_aimd_policy_or_default(policy: AimdPolicy | None = None) -> AimdPolicy:
    """Return ``policy``, the active catalog policy, or a minimal fail-safe policy."""
    if policy is not None:
        return policy
    loaded = load_active_aimd_policy()
    if loaded is not None:
        return loaded
    return AimdPolicy(1, 0.5, 1, 4, 30, ("retry-after", "x-ratelimit-*"))


def resolve_sweep_cooldown_skip_seconds(policy: AimdPolicy | None = None) -> float:
    """Return catalog-declared sweep cooldown skip threshold in seconds."""
    return float(active_aimd_policy_or_default(policy).sweep_cooldown_skip_seconds)


def resolve_degraded_model_cooldown_seconds(policy: AimdPolicy | None = None) -> float:
    """Return catalog-declared degraded model exploration cooldown in seconds."""
    return float(active_aimd_policy_or_default(policy).degraded_model_cooldown_seconds)


def resolve_default_max_concurrency(policy: AimdPolicy | None = None) -> int:
    """Return catalog-declared default max concurrency from active resilience policy."""
    return max(1, int(active_aimd_policy_or_default(policy).max_concurrency))


def _header_reset_window_seconds(observation: Mapping[str, Any], now: float) -> float | None:
    reset_val = _nonneg_int(observation.get("reset_value"))
    if reset_val is not None:
        if reset_val >= _UNIX_TIMESTAMP_FLOOR:
            return max(0.0, float(reset_val) - now)
        return float(reset_val)
    retry_after = _nonneg_int(observation.get("retry_after_seconds"))
    if retry_after is not None and retry_after > 0:
        return float(retry_after)
    return None


def _header_trickle_interval(
    observation: Mapping[str, Any] | None,
    policy: AimdPolicy,
    now: float,
) -> float:
    if not isinstance(observation, Mapping):
        return 0.0
    rem = _nonneg_int(observation.get("remaining_requests"))
    lim = _pos_int(observation.get("limit_requests"))
    reset_s = _header_reset_window_seconds(observation, now)
    cap = max(0.0, float(policy.max_trickle_interval_seconds))
    if rem is not None and rem > 0:
        low_ratio = lim is not None and (rem / lim) <= policy.low_headroom_ratio
        if rem <= _LOW_REMAINING_ABSOLUTE or low_ratio:
            window = reset_s if reset_s is not None and reset_s > 0 else _SECONDS_PER_MINUTE
            return min(cap, window / float(rem))
    if lim is not None and lim <= policy.tight_rpm_threshold:
        window = reset_s if reset_s is not None and reset_s > 0 else _SECONDS_PER_MINUTE
        return min(cap, window / float(lim))
    return 0.0


def compute_trickle_interval_seconds(  # noqa: PLR0913
    policy: AimdPolicy,
    *,
    rpm_limit: int | None = None,
    daily_request_limit: int | None = None,
    observation: Mapping[str, Any] | None = None,
    now: float = 0.0,
) -> float:
    """Compute smooth inter-request trickle spacing from live headers and catalog ceilings."""
    cap = max(0.0, float(policy.max_trickle_interval_seconds))
    if cap <= 0.0:
        return 0.0
    intervals: list[float] = []
    header_gap = _header_trickle_interval(observation, policy, now)
    if header_gap > 0.0:
        intervals.append(header_gap)
    rpm = _pos_int(rpm_limit)
    if rpm is not None and rpm <= policy.tight_rpm_threshold:
        intervals.append(min(cap, _SECONDS_PER_MINUTE / float(rpm)))
    rpd = _pos_int(daily_request_limit)
    if rpd is not None and rpd <= policy.tight_daily_request_threshold:
        intervals.append(min(cap, _SECONDS_PER_ACTIVE_HOUR / float(rpd)))
    return round(max(intervals), 3) if intervals else 0.0


def _slot_quota_policy_ceiling(slot_entry: Mapping[str, Any], pol: AimdPolicy) -> int:
    ceiling = max(pol.min_concurrency, pol.max_concurrency)
    qp = slot_entry.get("quota_policy")
    if isinstance(qp, Mapping):
        budget = qp.get("monthly_budget_usd")
        if isinstance(budget, int | float) and not isinstance(budget, bool) and budget <= 0:
            ceiling = min(ceiling, pol.min_concurrency)
        rpd = _pos_int(qp.get("daily_request_limit"))
        if rpd is not None and rpd <= pol.tight_daily_request_threshold:
            ceiling = min(ceiling, pol.min_concurrency)
    return ceiling


def dynamic_pool_concurrency_ceiling(
    slot_entry: Mapping[str, Any] | None,
    *,
    policy: AimdPolicy | None = None,
    remaining_requests: int | None = None,
    limit_requests: int | None = None,
    has_pressure: bool = False,
) -> int:
    """Derive pool concurrency smoothly from live headroom and catalog RPM/daily ceilings."""
    pol = active_aimd_policy_or_default(policy)
    if has_pressure or (
        remaining_requests is not None and remaining_requests <= _LOW_REMAINING_ABSOLUTE
    ):
        return pol.min_concurrency
    ceiling = max(pol.min_concurrency, pol.max_concurrency)
    if remaining_requests is not None and remaining_requests > 0:
        ceiling = min(ceiling, remaining_requests)
    unit = max(1, int(pol.rpm_per_concurrency_unit))
    eff_rpm = _pos_int(limit_requests) or (
        _pos_int(slot_entry.get("rpm_limit")) if isinstance(slot_entry, Mapping) else None
    )
    if eff_rpm is not None and (
        eff_rpm <= pol.tight_rpm_threshold
        or (isinstance(slot_entry, Mapping) and str(slot_entry.get("quota_pool_key") or "").strip())
    ):
        ceiling = min(ceiling, max(pol.min_concurrency, eff_rpm // unit))
    if isinstance(slot_entry, Mapping):
        ceiling = min(ceiling, _slot_quota_policy_ceiling(slot_entry, pol))
    return max(pol.min_concurrency, ceiling)


__all__ = [
    "active_aimd_policy_or_default",
    "compute_trickle_interval_seconds",
    "dynamic_pool_concurrency_ceiling",
    "resolve_default_max_concurrency",
    "resolve_degraded_model_cooldown_seconds",
    "resolve_sweep_cooldown_skip_seconds",
]
