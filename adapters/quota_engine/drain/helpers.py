"""Shared lane-budget, scarcity, and checker-diversity helpers for offline drain planning."""

from __future__ import annotations

import sys
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any

from adapters.model_check_parts.model_lineage import (
    canonical_provider_key,
    evaluate_slot_pair_diversity,
)
from adapters.onboarding_parts.local_vram import (
    is_model_loaded_in_vram,
    probe_loaded_local_models,
)
from adapters.quota_engine.clock_resets import next_window_reset_utc, parse_iso_utc, utc_now
from adapters.quota_engine.engine import UnifiedQuotaEngine

_LONG_POLICIES: frozenset[str] = frozenset(
    {"calendar_midnight_tz", "calendar_month_utc", "rolling_24h"}
)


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


def min_optional_float(a: float | None, b: float | None) -> float | None:
    """Return the smaller of two optional floats, ignoring ``None``."""
    return b if a is None else (a if b is None else min(a, b))


def group_items_by_lane(items: Sequence[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    """Group planned drain items by their concurrency ``lane_key``."""
    by_lane: dict[str, list[Mapping[str, Any]]] = {}
    for item in items:
        key = f"{item['provider']}:{item['upstream_model']}"
        by_lane.setdefault(str(item.get("lane_key") or key), []).append(item)
    return by_lane


def resolve_drain_worker_count(
    exp_wave: Sequence[Mapping[str, Any]],
    std_wave: Sequence[Mapping[str, Any]],
    local_lanes: Sequence[Mapping[str, Any]],
    max_parallel_lanes: int | None,
) -> int:
    """Compute drain worker concurrency dynamically from distinct planned lanes."""
    if (
        isinstance(max_parallel_lanes, int)
        and not isinstance(max_parallel_lanes, bool)
        and max_parallel_lanes > 0
    ):
        return max_parallel_lanes
    cloud_keys = {
        str(item.get("lane_key") or f"{item['provider']}:{item['upstream_model']}")
        for item in (*exp_wave, *std_wave)
    }
    return max(1, len(cloud_keys) + (1 if local_lanes else 0))


def is_drain_reset_blocked(
    *, post_reset: bool, item: Mapping[str, Any], key: str, state: Any, cur: datetime
) -> bool:
    """Record crossed resets and return True when post-reset budget protection skips ``item``."""
    rdt = parse_iso_utc(item.get("reset_at_utc"))
    if not rdt or cur < rdt:
        return False
    state.resets.add(f"{key}@{item['reset_at_utc']}")
    if post_reset:
        return False
    if key not in state.post_reset_seen:
        state.post_reset_seen.add(key)
        state.skipped += 1
    return True


def _probe_warm_local_models(
    local_lanes: Sequence[Mapping[str, Any]],
    *,
    warm_local_models: Collection[str] | None,
    probe_transport: Any = None,
) -> list[str]:
    if warm_local_models is not None:
        return [str(m).strip() for m in warm_local_models if str(m).strip()]
    if "unittest" in sys.modules and probe_transport is None:
        return []
    endpoints: list[str] = []
    for lane in local_lanes:
        ep = str(lane.get("endpoint_url") or "").strip() or "http://localhost:11434/v1"
        if ep not in endpoints:
            endpoints.append(ep)
    found: list[str] = []
    for ep in endpoints:
        loaded = probe_loaded_local_models(ep, probe_transport=probe_transport)
        if loaded:
            found.extend(sorted(loaded))
    return found


def order_local_lanes_warm_first(
    local_lanes: Sequence[dict[str, Any]],
    *,
    warm_local_models: Collection[str] | None = None,
    probe_transport: Any = None,
) -> list[dict[str, Any]]:
    """Place a currently VRAM-resident local model at block index 0 when available."""
    lanes = list(local_lanes)
    if len(lanes) <= 1:
        return lanes
    loaded = _probe_warm_local_models(
        lanes, warm_local_models=warm_local_models, probe_transport=probe_transport
    )
    if not loaded:
        return lanes
    for idx, lane in enumerate(lanes):
        tag = str(lane.get("upstream_model") or "").strip()
        if tag and is_model_loaded_in_vram(tag, loaded) is True:
            return [lane, *lanes[:idx], *lanes[idx + 1 :]]
    return lanes


__all__ = [
    "diverse_checker_for_slot",
    "group_items_by_lane",
    "is_drain_reset_blocked",
    "is_scarce_quota",
    "min_optional_float",
    "order_local_lanes_warm_first",
    "pick_budget_window",
    "resolve_drain_worker_count",
    "slot_canonical_provider",
]
