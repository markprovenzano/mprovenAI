"""Scarcity protection and smooth late-window utilization ramp signals."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from adapters.quota_engine.clock_resets import next_window_reset_utc, parse_iso_utc


def _ramp_factor(hours: float | None, ramp_hours: float) -> float:
    if ramp_hours <= 0.0 or hours is None or hours >= ramp_hours:
        return 0.0
    return max(0.0, min(1.0, (ramp_hours - hours) / ramp_hours))


def compute_scarcity_signal(  # noqa: PLR0913
    engine: Any,
    quota: Any,
    *,
    stakes: str,
    active_drain_session: Mapping[str, Any] | None,
    current: datetime,
) -> dict[str, Any]:
    """Compute scarcity protection and smooth late-window utilization ramp multiplier."""
    long_p = {"calendar_midnight_tz", "calendar_month_utc"}
    high_s = {"high_stakes", "interactive"}
    all_w = [("account", w) for w in quota.account_windows] + [
        ("model", w) for w in quota.model_windows
    ]
    longs = [(sc, w) for sc, w in all_w if w.reset_policy in long_p and w.limit]
    if not longs:
        return {
            "is_scarce": False,
            "hours_until_reset": None,
            "remaining_ratio": 1.0,
            "scarcity_penalty": 0.0,
            "late_window_boost": 0.0,
            "effective_multiplier": 1.0,
        }
    st, spec = min(longs, key=lambda p: p[1].limit or 10**9)
    row = engine.refresh_window(quota, st, spec, current)
    pol = engine.catalog.scarcity_policy
    limit = int(row.get("limit_value") or spec.limit or 1)
    rem = max(0.0, min(1.0, (limit - int(row.get("used_value") or 0)) / float(max(1, limit))))
    rst = parse_iso_utc(row.get("reset_at_utc")) or next_window_reset_utc(
        spec.reset_policy, now=current, tz_name=spec.timezone or quota.reset_timezone
    )
    hrs = max(0.0, (rst - current).total_seconds() / 3600.0) if rst else None
    is_scarce = limit <= pol.scarce_rpd_ceiling
    sess = active_drain_session or engine.store.get_active_drain_session()
    in_drain = isinstance(sess, Mapping) and str(sess.get("status") or "").lower() == "running"
    ramp = _ramp_factor(hrs, float(pol.utilization_ramp_hours_before_reset))
    boost = round(0.5 * ramp * rem, 4) if rem > 0 else 0.0
    pen = 0.0
    if is_scarce and not in_drain and stakes not in high_s:
        pen = round(0.35 * (1.0 - ramp), 4)
    return {
        "is_scarce": is_scarce,
        "hours_until_reset": round(hrs, 3) if hrs is not None else None,
        "remaining_ratio": round(rem, 4),
        "scarcity_penalty": pen,
        "late_window_boost": boost,
        "effective_multiplier": round(max(0.1, 1.0 - pen + boost), 4),
    }


__all__ = ["compute_scarcity_signal"]
