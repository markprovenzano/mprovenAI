"""Shared lane-budget, scarcity, and checker-diversity helpers for offline drain planning."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from adapters.model_check_parts.model_lineage import (
    canonical_provider_key,
    evaluate_slot_pair_diversity,
)
from adapters.quota_engine.clock_resets import next_window_reset_utc, utc_now
from adapters.quota_engine.engine import UnifiedQuotaEngine

_LONG_POLICIES: frozenset[str] = frozenset({"calendar_midnight_tz", "calendar_month_utc"})


def slot_canonical_provider(slot: Mapping[str, Any]) -> str:
    """Resolve the canonical provider key for a catalog model slot."""
    ep = str(slot.get("endpoint_url") or "").strip() or None
    return canonical_provider_key(
        str(slot.get("provider") or ""),
        slot_id=str(slot.get("model_id") or ""),
        endpoint_url=ep,
    )


def diverse_checker_for_slot(
    drafter: Mapping[str, Any], pool: Sequence[Mapping[str, Any]]
) -> str | None:
    """Select the first distinct-provider, distinct-family checker in ``pool``."""
    mid = drafter.get("model_id")
    for cand in pool:
        if cand.get("model_id") != mid and not evaluate_slot_pair_diversity(drafter, cand):
            return str(cand["model_id"])
    return None


def pick_budget_window(quota: Any) -> tuple[str, Any, bool] | None:
    """Pick the governing long (or tightest short) quota window for drain budgeting."""
    windows = [("account", w) for w in quota.account_windows] + [
        ("model", w) for w in quota.model_windows
    ]
    longs = [
        (sc, w) for sc, w in windows if w.reset_policy in _LONG_POLICIES and w.limit is not None
    ]
    pool = longs or [(sc, w) for sc, w in windows if w.limit is not None]
    if not pool:
        return None
    sc, spec = min(pool, key=lambda p: p[1].limit if p[1].limit is not None else 10**9)
    return sc, spec, bool(longs)


def _effective_window_limit(
    engine: UnifiedQuotaEngine | None, quota: Any, scope_type: str, w: Any, now: datetime
) -> int | None:
    if engine is not None:
        raw_lim = engine.refresh_window(quota, scope_type, w, now).get("limit_value")
        if isinstance(raw_lim, int) and not isinstance(raw_lim, bool):
            return raw_lim
    return w.limit


def _is_scarce_window(w: Any, limit: int | None, ceiling: int, now: datetime) -> bool:
    if w.reset_policy not in _LONG_POLICIES or w.metric != "requests" or limit is None:
        return False
    if limit <= 0:
        return True
    if w.reset_policy == "calendar_month_utc":
        reset_dt = next_window_reset_utc("calendar_month_utc", now=now)
        days = max(1.0, (reset_dt - now).total_seconds() / 86400.0) if reset_dt else 1.0
        return (float(limit) / days) <= float(ceiling)
    return limit <= ceiling


def is_scarce_quota(
    quota: Any,
    ceiling: int,
    *,
    current: datetime | None = None,
    engine: UnifiedQuotaEngine | None = None,
) -> bool:
    """Return True when ``quota`` contains a scarce daily or monthly request window."""
    now = utc_now(current)
    scoped = [("account", w) for w in quota.account_windows] + [
        ("model", w) for w in quota.model_windows
    ]
    return any(
        _is_scarce_window(w, _effective_window_limit(engine, quota, sc, w, now), ceiling, now)
        for sc, w in scoped
    )


__all__ = [
    "diverse_checker_for_slot",
    "is_scarce_quota",
    "pick_budget_window",
    "slot_canonical_provider",
]
