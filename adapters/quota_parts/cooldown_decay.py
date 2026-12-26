"""Bounded cooldown decay and stale lockout recovery for bucket and shared pool state."""

from __future__ import annotations

from typing import Any

from adapters.quota_parts.admission_policy import AdmissionPolicy, load_admission_policy


def _nonneg_float(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or float(value) < 0:
        return 0.0
    return float(value)


def _resolve_lockout_cap_seconds(
    *,
    is_daily: bool,
    streak: int,
    single_429_max_lockout_seconds: float,
    multi_429_max_lockout_seconds: float,
    daily_quota_reprobe_interval_seconds: float,
) -> float:
    if is_daily:
        return max(1.0, float(daily_quota_reprobe_interval_seconds))
    if streak <= 1:
        return max(1.0, float(single_429_max_lockout_seconds))
    return max(1.0, float(multi_429_max_lockout_seconds))


def _resolve_decay_bounds(  # noqa: PLR0913
    policy: AdmissionPolicy | None,
    *,
    single_429_max_lockout_seconds: float | None = None,
    multi_429_max_lockout_seconds: float | None = None,
    daily_quota_reprobe_interval_seconds: float | None = None,
    stale_header_grace_seconds: float | None = None,
    daily_header_min_seconds: float | None = None,
) -> tuple[float, float, float, float, float]:
    pol = policy or load_admission_policy()
    single_cap = (
        pol.single_429_max_lockout_seconds
        if single_429_max_lockout_seconds is None
        else float(single_429_max_lockout_seconds)
    )
    multi_cap = (
        pol.multi_429_max_lockout_seconds
        if multi_429_max_lockout_seconds is None
        else float(multi_429_max_lockout_seconds)
    )
    daily_cap = (
        pol.daily_quota_reprobe_interval_seconds
        if daily_quota_reprobe_interval_seconds is None
        else float(daily_quota_reprobe_interval_seconds)
    )
    grace = (
        pol.stale_header_grace_seconds
        if stale_header_grace_seconds is None
        else float(stale_header_grace_seconds)
    )
    daily_hdr_min = (
        pol.daily_header_min_seconds
        if daily_header_min_seconds is None
        else float(daily_header_min_seconds)
    )
    return (
        max(1.0, single_cap),
        max(1.0, multi_cap),
        max(1.0, daily_cap),
        max(0.0, grace),
        max(1.0, daily_hdr_min),
    )


def _honors_provider_header_wait(state: Any) -> bool:
    """Return True when live provider headers supplied the authoritative reset window."""
    return str(getattr(state, "quota_source", "") or "") == "provider_header"


def _cap_active_cooldown(state: Any, *, now: float, cap_s: float) -> tuple[float, bool]:
    cool_until = _nonneg_float(getattr(state, "cooldown_until", 0.0))
    if cool_until <= now:
        return cool_until, False
    if _honors_provider_header_wait(state):
        return cool_until, False
    cap_until = now + cap_s
    if cool_until > cap_until:
        state.cooldown_until = cap_until
        return cap_until, True
    return cool_until, False


def _header_lockout_cap_seconds(  # noqa: PLR0913
    *,
    header_until: float,
    now: float,
    is_daily: bool,
    streak: int,
    single_cap: float,
    multi_cap: float,
    daily_cap: float,
    daily_header_min_seconds: float,
) -> float:
    header_is_daily = is_daily or (header_until - now) >= daily_header_min_seconds
    return _resolve_lockout_cap_seconds(
        is_daily=header_is_daily,
        streak=streak,
        single_429_max_lockout_seconds=single_cap,
        multi_429_max_lockout_seconds=multi_cap,
        daily_quota_reprobe_interval_seconds=daily_cap,
    )


def _cap_active_header_reset(  # noqa: PLR0913
    state: Any,
    *,
    now: float,
    is_daily: bool,
    streak: int,
    single_cap: float,
    multi_cap: float,
    daily_cap: float,
    daily_header_min_seconds: float,
) -> tuple[float, bool]:
    header_until = _nonneg_float(getattr(state, "header_reset_until", 0.0))
    if header_until <= now:
        return header_until, False
    if _honors_provider_header_wait(state):
        return header_until, False
    cap_s = _header_lockout_cap_seconds(
        header_until=header_until,
        now=now,
        is_daily=is_daily,
        streak=streak,
        single_cap=single_cap,
        multi_cap=multi_cap,
        daily_cap=daily_cap,
        daily_header_min_seconds=daily_header_min_seconds,
    )
    cap_until = now + cap_s
    if header_until > cap_until:
        state.header_reset_until = cap_until
        return cap_until, True
    return header_until, False


def _clear_expired_header_reset(state: Any, *, now: float, grace: float) -> tuple[float, bool]:
    header_until = _nonneg_float(getattr(state, "header_reset_until", 0.0))
    if header_until <= 0.0:
        return 0.0, False
    reset_at = _nonneg_float(getattr(state, "headroom_reset_at", 0.0))
    past_grace = reset_at > 0.0 and now >= reset_at + grace
    if header_until <= now or past_grace:
        state.header_reset_until = 0.0
        if reset_at > 0.0 and now >= reset_at:
            state.headroom_reset_at = 0.0
        return 0.0, True
    return header_until, False


def _reset_expired_pressure(
    state: Any, *, cool_until: float, is_daily: bool, streak: int
) -> tuple[bool, bool]:
    changed = False
    expired_pressure = False
    if cool_until > 0.0:
        state.cooldown_until = 0.0
        changed = True
    if streak > 0 or is_daily or getattr(state, "quota_cap_scope", None):
        state.consecutive_pressure = 0
        state.quota_cap_scope = None
        expired_pressure = True
        changed = True
    has_no_rem = (
        getattr(state, "remaining_requests", None) is None
        and getattr(state, "remaining_tokens", None) is None
    )
    if has_no_rem and _nonneg_float(getattr(state, "min_interval_seconds", 0.0)) > 0.0:
        state.min_interval_seconds = 0.0
        changed = True
    return changed, expired_pressure


def decay_one_cooldown_state(  # noqa: PLR0913
    state: Any,
    *,
    now: float,
    single_429_max_lockout_seconds: float,
    multi_429_max_lockout_seconds: float,
    daily_quota_reprobe_interval_seconds: float,
    stale_header_grace_seconds: float,
    daily_header_min_seconds: float | None = None,
    daily_scope: str = "daily_quota_cap",
) -> tuple[bool, bool]:
    """Honor live provider-header waits, decay headerless lockouts, and clear stale headers.

    Returns ``(changed, expired_pressure)``.
    """
    if state is None:
        return False, False
    is_daily = str(getattr(state, "quota_cap_scope", "") or "") == daily_scope
    streak = int(getattr(state, "consecutive_pressure", 0) or 0)
    daily_hdr_min = max(
        1.0,
        load_admission_policy().daily_header_min_seconds
        if daily_header_min_seconds is None
        else float(daily_header_min_seconds),
    )
    cap_s = _resolve_lockout_cap_seconds(
        is_daily=is_daily,
        streak=streak,
        single_429_max_lockout_seconds=single_429_max_lockout_seconds,
        multi_429_max_lockout_seconds=multi_429_max_lockout_seconds,
        daily_quota_reprobe_interval_seconds=daily_quota_reprobe_interval_seconds,
    )
    cool_until, capped = _cap_active_cooldown(state, now=now, cap_s=cap_s)
    header_until, header_cleared = _clear_expired_header_reset(
        state, now=now, grace=max(0.0, float(stale_header_grace_seconds))
    )
    header_capped = False
    if header_until > now:
        header_until, header_capped = _cap_active_header_reset(
            state,
            now=now,
            is_daily=is_daily,
            streak=streak,
            single_cap=max(1.0, float(single_429_max_lockout_seconds)),
            multi_cap=max(1.0, float(multi_429_max_lockout_seconds)),
            daily_cap=max(1.0, float(daily_quota_reprobe_interval_seconds)),
            daily_header_min_seconds=daily_hdr_min,
        )
    changed = capped or header_cleared or header_capped
    if cool_until > now or header_until > now:
        return changed, False
    reset_changed, expired_pressure = _reset_expired_pressure(
        state, cool_until=cool_until, is_daily=is_daily, streak=streak
    )
    return (changed or reset_changed), (expired_pressure or header_cleared)


def decay_pair_cooldowns(  # noqa: PLR0913
    bucket: Any,
    pool: Any,
    *,
    now: float,
    policy: AdmissionPolicy | None = None,
    single_429_max_lockout_seconds: float | None = None,
    multi_429_max_lockout_seconds: float | None = None,
    daily_quota_reprobe_interval_seconds: float | None = None,
    stale_header_grace_seconds: float | None = None,
    daily_header_min_seconds: float | None = None,
    daily_scope: str = "daily_quota_cap",
) -> tuple[bool, bool]:
    """Decay bounded cooldowns across ``bucket`` and ``pool``, returning ``(changed, reprobe)``."""
    single_cap, multi_cap, daily_cap, grace, daily_hdr_min = _resolve_decay_bounds(
        policy,
        single_429_max_lockout_seconds=single_429_max_lockout_seconds,
        multi_429_max_lockout_seconds=multi_429_max_lockout_seconds,
        daily_quota_reprobe_interval_seconds=daily_quota_reprobe_interval_seconds,
        stale_header_grace_seconds=stale_header_grace_seconds,
        daily_header_min_seconds=daily_header_min_seconds,
    )
    b_changed, b_expired = decay_one_cooldown_state(
        bucket,
        now=now,
        single_429_max_lockout_seconds=single_cap,
        multi_429_max_lockout_seconds=multi_cap,
        daily_quota_reprobe_interval_seconds=daily_cap,
        stale_header_grace_seconds=grace,
        daily_header_min_seconds=daily_hdr_min,
        daily_scope=daily_scope,
    )
    p_changed, p_expired = decay_one_cooldown_state(
        pool,
        now=now,
        single_429_max_lockout_seconds=single_cap,
        multi_429_max_lockout_seconds=multi_cap,
        daily_quota_reprobe_interval_seconds=daily_cap,
        stale_header_grace_seconds=grace,
        daily_header_min_seconds=daily_hdr_min,
        daily_scope=daily_scope,
    )
    return (b_changed or p_changed), (b_expired or p_expired)


def effective_decayed_cooldown_seconds(
    state: Any,
    *,
    now: float,
    policy: AdmissionPolicy | None = None,
    daily_scope: str = "daily_quota_cap",
) -> float:
    """Compute non-destructive decayed cooldown seconds for status rendering without mutating."""
    if state is None:
        return 0.0
    single_cap, multi_cap, daily_cap, grace, daily_hdr_min = _resolve_decay_bounds(policy)
    is_daily = str(getattr(state, "quota_cap_scope", "") or "") == daily_scope
    streak = int(getattr(state, "consecutive_pressure", 0) or 0)
    cool_until = _nonneg_float(getattr(state, "cooldown_until", 0.0))
    honor_header = _honors_provider_header_wait(state)
    eff_cool = 0.0
    if cool_until > now:
        if honor_header:
            eff_cool = cool_until - now
        else:
            cap_s = _resolve_lockout_cap_seconds(
                is_daily=is_daily,
                streak=streak,
                single_429_max_lockout_seconds=single_cap,
                multi_429_max_lockout_seconds=multi_cap,
                daily_quota_reprobe_interval_seconds=daily_cap,
            )
            eff_cool = min(cool_until, now + cap_s) - now
    header_until = _nonneg_float(getattr(state, "header_reset_until", 0.0))
    reset_at = _nonneg_float(getattr(state, "headroom_reset_at", 0.0))
    eff_header = 0.0
    if header_until > now and not (reset_at > 0.0 and now >= reset_at + grace):
        if honor_header:
            eff_header = header_until - now
        else:
            header_cap_s = _header_lockout_cap_seconds(
                header_until=header_until,
                now=now,
                is_daily=is_daily,
                streak=streak,
                single_cap=single_cap,
                multi_cap=multi_cap,
                daily_cap=daily_cap,
                daily_header_min_seconds=daily_hdr_min,
            )
            eff_header = min(header_until, now + header_cap_s) - now
    return round(max(0.0, eff_cool, eff_header), 3)


__all__ = [
    "decay_one_cooldown_state",
    "decay_pair_cooldowns",
    "effective_decayed_cooldown_seconds",
]
