"""Scope-aware latency budgets, P50 helpers, and Eval Lab technical weight targets."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


def _num(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def median_latency_ms(values: Sequence[float]) -> float | None:
    """Return the outlier-resistant median latency, or None when ``values`` is empty."""
    ordered = sorted(float(item) for item in values)
    if not ordered:
        return None
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def is_local_runtime_scope(slot_metrics: Mapping[str, Any]) -> bool:
    """Return True when slot identity or provider marks a local runtime scope."""
    slot_id = str(slot_metrics.get("slot_id") or "").strip().lower()
    provider = str(slot_metrics.get("provider") or "").strip().lower()
    scope = str(slot_metrics.get("runtime_scope") or "").strip().lower()
    if scope == "local":
        return True
    return slot_id.startswith("local") or provider.startswith("local")


def resolve_latency_budget_ms(slot_metrics: Mapping[str, Any], bounds: Mapping[str, Any]) -> float:
    """Pick the declarative local or cloud latency budget for one slot."""
    cloud = max(1.0, _num(bounds.get("latency_budget_ms"), 5000.0))
    local = max(1.0, _num(bounds.get("local_latency_budget_ms"), 30000.0))
    return local if is_local_runtime_scope(slot_metrics) else cloud


def capability_latency_ms(slot_metrics: Mapping[str, Any]) -> float:
    """Prefer P50 passing-capability latency, then the dossier average."""
    if slot_metrics.get("p50_latency_ms") is not None:
        return max(0.0, _num(slot_metrics.get("p50_latency_ms"), 0.0))
    return max(0.0, _num(slot_metrics.get("avg_latency_ms"), 0.0))


def technical_target_weight(
    slot_metrics: Mapping[str, Any],
    policy: Mapping[str, Any],
) -> float:
    """Map Eval Lab pass rate and in-budget P50 latency onto a [0, 1] target weight."""
    bounds = policy.get("potential_proxy_bounds")
    bounds_map = bounds if isinstance(bounds, Mapping) else {}
    pass_rate = _clamp(_num(slot_metrics.get("pass_rate"), 0.0), 0.0, 1.0)
    latency = capability_latency_ms(slot_metrics)
    budget = resolve_latency_budget_ms(slot_metrics, bounds_map)
    lat_factor = min(1.0, budget / latency) if latency > 0.0 else 1.0
    lift_weight = _clamp(_num(bounds_map.get("skill_lift_bonus_weight"), 0.25), 0.0, 1.0)
    raw_lift = slot_metrics.get("avg_skill_lift_delta")
    lift_boost = 0.0 if raw_lift is None else lift_weight * max(0.0, _num(raw_lift, 0.0))
    return _clamp((pass_rate * lat_factor) + lift_boost, 0.0, 1.0)
