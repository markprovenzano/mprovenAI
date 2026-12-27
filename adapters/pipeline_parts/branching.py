"""Headroom-aware per-slice routing for catalog-capped bounded branching sub-loops."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.model_check_parts.model_lineage import normalize_model_lineage
from adapters.pipeline_parts.routing import select_pipeline_route
from adapters.quota_parts.admission import TelemetryAdmissionController
from mprovenAI.harness.loop.branch_merge import run_bounded_branching_subloops
from mprovenAI.harness.loop.branching import (
    BoundedBranchingPolicy,
    decompose_plan_into_subloops,
    load_bounded_branching_policy,
)

BranchCallback = Callable[[Mapping[str, Any], Mapping[str, Any]], Mapping[str, Any]]


def _slot_provider_lineage(slot_id: str, by_id: Mapping[str, Mapping[str, Any]]) -> tuple[str, str]:
    entry = by_id.get(slot_id, {})
    provider = str(entry.get("provider") or "").strip()
    lineage = normalize_model_lineage(str(entry.get("upstream_model") or "") or None) or ""
    return provider, lineage


def _spread_ready_slots(
    ready_slot_ids: Sequence[str],
    by_id: Mapping[str, Mapping[str, Any]],
    *,
    used_providers: Collection[str],
    used_lineages: Collection[str],
    require_distinct: bool,
) -> list[str]:
    unused: list[str] = []
    fallback: list[str] = []
    for sid in ready_slot_ids:
        if sid not in by_id:
            continue
        provider, lineage = _slot_provider_lineage(sid, by_id)
        distinct = provider not in used_providers and (
            not require_distinct or lineage not in used_lineages
        )
        (unused if distinct else fallback).append(sid)
    return unused or fallback or [sid for sid in ready_slot_ids if sid in by_id]


def route_bounded_branch_slices(  # noqa: PLR0913
    slices: Sequence[Mapping[str, Any]],
    *,
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    ready_slot_ids: Sequence[str],
    admission: TelemetryAdmissionController,
    policy: BoundedBranchingPolicy | None = None,
    harness_id: str = "dev",
    task_class: str = "standard",
    feedback: Mapping[str, Any] | None = None,
    analytics_db_path: Path | str | None = None,
    quota_state: Mapping[str, Any] | None = None,
    harnesses_catalog: Mapping[str, Any] | None = None,
    loaded_local_models: Collection[str] | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Select a headroom-aware route per sub-slice, spreading load across providers."""
    active = policy or load_bounded_branching_policy()
    require_distinct = bool(active.distinct_lineage_review_required) if active else True
    raw = (
        models_catalog.get("models", []) if isinstance(models_catalog, Mapping) else models_catalog
    )
    by_id = {
        str(item.get("model_id") or "").strip(): item
        for item in (raw or ())
        if isinstance(item, Mapping) and str(item.get("model_id") or "").strip()
    }
    used_providers: set[str] = set()
    used_lineages: set[str] = set()
    routed: list[dict[str, Any]] = []
    for record in slices:
        candidates = _spread_ready_slots(
            ready_slot_ids,
            by_id,
            used_providers=used_providers,
            used_lineages=used_lineages,
            require_distinct=require_distinct,
        )
        route = select_pipeline_route(
            models_catalog=models_catalog,
            ready_slot_ids=candidates,
            admission=admission,
            harness_id=harness_id,
            task_class=task_class,
            feedback=feedback,
            analytics_db_path=analytics_db_path,
            harnesses_catalog=harnesses_catalog,
            quota_state=quota_state,
            loaded_local_models=loaded_local_models,
            now=now,
        )
        drafter = str(route.get("drafter_slot_id") or "")
        provider, lineage = _slot_provider_lineage(drafter, by_id)
        if provider:
            used_providers.add(provider)
        if lineage:
            used_lineages.add(lineage)
        routed.append(
            {
                "slice_id": str(record.get("slice_id") or record.get("subloop_id") or ""),
                "parent_goal_id": str(record.get("parent_goal_id") or ""),
                "spawn_reason": str(record.get("spawn_reason") or ""),
                "route": route,
                "drafter_slot_id": drafter or None,
                "provider": provider or None,
                "canonical_lineage": lineage or None,
            }
        )
    return routed


def run_routed_bounded_branching(  # noqa: PLR0913
    plan: Mapping[str, Any],
    *,
    ledger: Mapping[str, Any],
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    ready_slot_ids: Sequence[str],
    admission: TelemetryAdmissionController,
    branch_callback: BranchCallback,
    policy: BoundedBranchingPolicy | None = None,
    gate_checker: Callable[[Mapping[str, Any]], bool] | None = None,
    cycle_budget: int | None = None,
    harness_id: str = "dev",
    feedback: Mapping[str, Any] | None = None,
    quota_state: Mapping[str, Any] | None = None,
    harnesses_catalog: Mapping[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Route each bounded sub-slice through compute-cloud scoring, then merge or roll back."""
    active = policy or load_bounded_branching_policy()
    if active is None:
        return run_bounded_branching_subloops(
            plan, ledger=ledger, branch_runner=branch_callback, policy=active
        )
    records, breach = decompose_plan_into_subloops(plan, active)
    routes = (
        []
        if breach
        else route_bounded_branch_slices(
            records,
            models_catalog=models_catalog,
            ready_slot_ids=ready_slot_ids,
            admission=admission,
            policy=active,
            harness_id=harness_id,
            feedback=feedback,
            quota_state=quota_state,
            harnesses_catalog=harnesses_catalog,
            now=now,
        )
    )
    by_slice = {str(item.get("slice_id") or ""): item for item in routes}

    def _runner(record: Mapping[str, Any], projected: Mapping[str, Any]) -> Mapping[str, Any]:
        routed = by_slice.get(str(record.get("slice_id") or ""), {})
        payload = dict(branch_callback(record, projected))
        payload["routing"] = routed
        return payload

    result = run_bounded_branching_subloops(
        plan,
        ledger=ledger,
        branch_runner=_runner,
        policy=active,
        gate_checker=gate_checker,
        cycle_budget=cycle_budget,
    )
    result["slice_routes"] = routes
    result["catalogs_mutated"] = False
    return result


__all__ = [
    "BranchCallback",
    "route_bounded_branch_slices",
    "run_routed_bounded_branching",
]
