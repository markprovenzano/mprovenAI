"""Headroom-driven dynamic trickle spacing and concurrency math across arbitrary windows."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

from adapters.quota_parts.policy import AimdPolicy, load_active_aimd_policy
from adapters.quota_parts.windows import WindowUsageState, windows_headroom_trickle_seconds

_SECONDS_PER_MINUTE = 60.0
_LOW_REMAINING_ABSOLUTE = 2
# safety-invariant: Unix epoch vs relative duration boundary (1e9 s)
_UNIX_TIMESTAMP_FLOOR = 1_000_000_000
_UNIT_SECONDS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}


def _match_unit(text: str, index: int) -> str | None:
    return next((u for u in ("ms", "h", "m", "s") if text.startswith(u, index)), None)


def duration_to_seconds(text: str) -> int | None:
    """Parse a non-negative duration such as ``6s``, ``500ms``, ``1m30s``, or ``2m``."""
    raw = text.strip().lower()
    if not raw:
        return None
    if raw.isdigit():
        return int(raw)
    total, index, saw_unit = 0.0, 0, False
    while index < len(raw):
        start = index
        while index < len(raw) and raw[index].isdigit():
            index += 1
        if index == start or index >= len(raw) or (unit := _match_unit(raw, index)) is None:
            return None
        total += int(raw[start:index]) * _UNIT_SECONDS[unit]
        index += len(unit)
        saw_unit = True
    return max(0, math.ceil(total)) if saw_unit else None


def _http_date_delay(text: str, now: datetime) -> int | None:
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    parsed = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    current = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    return max(0, math.ceil((parsed - current).total_seconds()))


def seconds_from_header_value(value: str, *, now: datetime | None = None) -> int | None:
    """Convert an integer, duration, or HTTP-date header value into whole seconds."""
    text = value.strip()
    if not text:
        return None
    dur = duration_to_seconds(text)
    return dur if dur is not None else _http_date_delay(text, now or datetime.now(UTC))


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
    *,
    has_pressure: bool = False,
) -> float:
    if not isinstance(observation, Mapping):
        return 0.0
    rem = _nonneg_int(observation.get("remaining_requests"))
    lim = _pos_int(observation.get("limit_requests"))
    reset_s = _header_reset_window_seconds(observation, now)
    cap = max(0.0, float(policy.max_trickle_interval_seconds))
    if rem is not None and rem > 0:
        low_ratio = lim is not None and (rem / lim) <= policy.low_headroom_ratio
        if rem <= _LOW_REMAINING_ABSOLUTE or low_ratio or has_pressure:
            window = reset_s if reset_s is not None and reset_s > 0 else _SECONDS_PER_MINUTE
            return min(cap, window / float(rem))
    if has_pressure and lim is not None and lim > 0:
        window = reset_s if reset_s is not None and reset_s > 0 else _SECONDS_PER_MINUTE
        return min(cap, window / float(lim))
    return 0.0


def compute_trickle_interval_seconds(  # noqa: PLR0913
    policy: AimdPolicy,
    *,
    rpm_limit: int | None = None,
    daily_request_limit: int | None = None,
    observation: Mapping[str, Any] | None = None,
    window_trackers: Mapping[int, WindowUsageState] | None = None,
    has_pressure: bool = False,
    now: float = 0.0,
) -> float:
    """Compute headroom-triggered inter-request trickle spacing; zero when headroom is open."""
    del daily_request_limit
    cap = max(0.0, float(policy.max_trickle_interval_seconds))
    if cap <= 0.0:
        return 0.0
    intervals: list[float] = []
    if (
        header_gap := _header_trickle_interval(observation, policy, now, has_pressure=has_pressure)
    ) > 0:
        intervals.append(header_gap)
    if (
        window_trackers
        and (win_gap := windows_headroom_trickle_seconds(window_trackers, policy, now)) > 0
    ):
        intervals.append(win_gap)
    if has_pressure and not intervals:
        rpm = _pos_int(rpm_limit)
        if rpm is not None:
            intervals.append(min(cap, _SECONDS_PER_MINUTE / float(rpm)))
        elif window_trackers:
            shortest = min(window_trackers.values(), key=lambda st: st.window_seconds)
            if shortest.request_limit and shortest.request_limit > 0:
                intervals.append(
                    min(cap, float(shortest.window_seconds) / float(shortest.request_limit))
                )
    return round(max(intervals), 3) if intervals else 0.0


def dynamic_pool_concurrency_ceiling(
    slot_entry: Mapping[str, Any] | None,
    *,
    policy: AimdPolicy | None = None,
    remaining_requests: int | None = None,
    limit_requests: int | None = None,
    has_pressure: bool = False,
) -> int:
    """Derive pool concurrency from live headroom and rate capacity without tier choking."""
    pol = active_aimd_policy_or_default(policy)
    if has_pressure or (
        remaining_requests is not None and remaining_requests <= _LOW_REMAINING_ABSOLUTE
    ):
        return pol.min_concurrency
    ceiling = max(pol.min_concurrency, pol.max_concurrency)
    if remaining_requests is not None and remaining_requests > 0:
        ceiling = min(ceiling, remaining_requests)
    if isinstance(slot_entry, Mapping) and isinstance(slot_entry.get("quota_windows"), list):
        raw_w = slot_entry["quota_windows"]
        if not raw_w and remaining_requests is None and limit_requests is None:
            return ceiling
    unit = max(1, int(pol.rpm_per_concurrency_unit))
    eff_rpm = _pos_int(limit_requests) or (
        _pos_int(slot_entry.get("rpm_limit")) if isinstance(slot_entry, Mapping) else None
    )
    if eff_rpm is not None and (
        eff_rpm <= pol.tight_rpm_threshold
        or (isinstance(slot_entry, Mapping) and str(slot_entry.get("quota_pool_key") or "").strip())
    ):
        ceiling = min(ceiling, max(pol.min_concurrency, eff_rpm // unit))
    return max(pol.min_concurrency, ceiling)


__all__ = [
    "active_aimd_policy_or_default",
    "compute_trickle_interval_seconds",
    "duration_to_seconds",
    "dynamic_pool_concurrency_ceiling",
    "resolve_default_max_concurrency",
    "resolve_degraded_model_cooldown_seconds",
    "resolve_sweep_cooldown_skip_seconds",
    "seconds_from_header_value",
]
