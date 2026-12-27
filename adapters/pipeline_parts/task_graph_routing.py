"""Headroom-aware per-wave routing with distinct-provider and distinct-lineage spread."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.model_check_parts.model_lineage import (
    canonical_provider_key,
    normalize_model_lineage,
)
from adapters.pipeline_parts.receipt import catalog_tree_fingerprint
from adapters.pipeline_parts.routing import select_pipeline_route
from adapters.pipeline_parts.worktree_bridge import apply_verified_deltas_atomic
from adapters.quota_parts.admission import TelemetryAdmissionController
from mprovenAI.harness.loop.branch_merge import rollback_parent_step
from mprovenAI.harness.loop.task_graph import TaskGraphPolicy, load_task_graph_policy
from mprovenAI.harness.loop.task_graph_exec import merge_task_graph_deltas
from mprovenAI.harness.runtime_policy import redact_payload_values


def _slot_provider_lineage(slot_id: str, by_id: Mapping[str, Mapping[str, Any]]) -> tuple[str, str]:
    entry = by_id.get(slot_id, {})
    provider = canonical_provider_key(
        str(entry.get("provider") or ""),
        slot_id=slot_id,
        endpoint_url=str(entry.get("endpoint_url") or "") or None,
    )
    lineage = normalize_model_lineage(str(entry.get("upstream_model") or "") or None) or ""
    return provider, lineage


def _spread_candidates(
    ready_slot_ids: Sequence[str],
    by_id: Mapping[str, Mapping[str, Any]],
    *,
    used_providers: Collection[str],
    used_lineages: Collection[str],
    require_distinct: bool,
) -> list[str]:
    distinct_list: list[str] = []
    fallback: list[str] = []
    for sid in ready_slot_ids:
        if sid not in by_id:
            continue
        provider, lineage = _slot_provider_lineage(sid, by_id)
        is_distinct = provider not in used_providers and (
            not require_distinct or lineage not in used_lineages
        )
        (distinct_list if is_distinct else fallback).append(sid)
    return distinct_list or fallback or [sid for sid in ready_slot_ids if sid in by_id]


def route_task_graph_wave(  # noqa: PLR0913
    wave_nodes: Sequence[Mapping[str, Any]],
    *,
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    ready_slot_ids: Sequence[str],
    admission: TelemetryAdmissionController,
    policy: TaskGraphPolicy | None = None,
    harness_id: str = "dev",
    feedback: Mapping[str, Any] | None = None,
    analytics_db_path: Path | str | None = None,
    quota_state: Mapping[str, Any] | None = None,
    harnesses_catalog: Mapping[str, Any] | None = None,
    loaded_local_models: Collection[str] | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Route each node in a DAG wave via headroom-aware scoring with provider/lineage spread."""
    active = policy or load_task_graph_policy()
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
    for node in wave_nodes:
        candidates = _spread_candidates(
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
            task_class=str(node.get("task_class") or "standard"),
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
                "node_id": str(node.get("node_id") or ""),
                "parent_goal_id": str(node.get("parent_goal_id") or ""),
                "spawn_reason": str(node.get("spawn_reason") or ""),
                "route": route,
                "drafter_slot_id": drafter or None,
                "provider": provider or None,
                "canonical_lineage": lineage or None,
            }
        )
    return routed


def all_worktrees_cleaned(node_results: Sequence[Mapping[str, Any]]) -> bool:
    """Return True when every recorded node worktree path has been removed."""
    return all(
        not Path(str(row.get("worktree_path") or "")).exists()
        for row in node_results
        if row.get("worktree_path")
    )


def blocked_worktree_result(  # noqa: PLR0913
    *,
    parent_ledger: Mapping[str, Any],
    waves: Sequence[Sequence[Mapping[str, Any]]],
    node_results: Sequence[Mapping[str, Any]],
    routes: Sequence[Mapping[str, Any]],
    reason: str,
    stages: Sequence[str],
    catalogs_mutated: bool,
) -> dict[str, Any]:
    """Assemble a redacted fail-closed blocked result with atomic parent rollback."""
    payload: dict[str, Any] = {
        "status": "blocked",
        "final_state": "BLOCKED",
        "reason": reason,
        "stages_executed": list(stages),
        "waves": [[str(item["node_id"]) for item in wave] for wave in waves],
        "peak_parallelism": max((len(wave) for wave in waves), default=0),
        "nodes": [dict(item) for item in node_results],
        "node_routes": [dict(item) for item in routes],
        "merged_delta": {"files": {}, "ledger": {}},
        "touched_files": [],
        "ledger": rollback_parent_step(parent_ledger),
        "rolled_back": True,
        "worktrees_cleaned": all_worktrees_cleaned(node_results),
        "approval_required": True,
        "catalogs_mutated": catalogs_mutated,
    }
    return dict(redact_payload_values(payload, redact_pii=True))


def finalize_worktree_merge(  # noqa: PLR0913
    *,
    root: Path,
    cat_before: str,
    parent: Mapping[str, Any],
    waves: Sequence[Sequence[Mapping[str, Any]]],
    all_results: Sequence[Mapping[str, Any]],
    all_routes: Sequence[Mapping[str, Any]],
    active: TaskGraphPolicy,
    stages: list[str],
    dry_run: bool,
    allow_catalog_edits: bool,
) -> dict[str, Any]:
    """Merge verified wave deltas, apply atomically unless dry-run, and return redacted receipt."""
    stages.append("merge")
    merged, conflicts = merge_task_graph_deltas(all_results, active)
    if conflicts:
        return blocked_worktree_result(
            parent_ledger=parent,
            waves=waves,
            node_results=all_results,
            routes=all_routes,
            reason="conflicting_delta",
            stages=[*stages, "rollback"],
            catalogs_mutated=catalog_tree_fingerprint(root / "catalogs") != cat_before,
        )
    apply_res = apply_verified_deltas_atomic(
        root, merged["files"], dry_run=dry_run, allow_catalog_edits=allow_catalog_edits
    )
    if apply_res["violations"]:
        return blocked_worktree_result(
            parent_ledger=parent,
            waves=waves,
            node_results=all_results,
            routes=all_routes,
            reason=str(apply_res["violations"][0]),
            stages=[*stages, "rollback"],
            catalogs_mutated=catalog_tree_fingerprint(root / "catalogs") != cat_before,
        )
    payload: dict[str, Any] = {
        "status": "ok",
        "final_state": "ADVANCED",
        "reason": "merged",
        "stages_executed": stages,
        "waves": [[str(item["node_id"]) for item in wave] for wave in waves],
        "peak_parallelism": max((len(wave) for wave in waves), default=0),
        "nodes": list(all_results),
        "node_routes": list(all_routes),
        "merged_delta": merged,
        "touched_files": list(apply_res["touched_files"]),
        "applied": bool(apply_res["applied"]),
        "dry_run": bool(dry_run),
        "ledger": {**parent, **dict(merged.get("ledger") or {})},
        "rolled_back": False,
        "worktrees_cleaned": all_worktrees_cleaned(all_results),
        "approval_required": True,
        "catalogs_mutated": catalog_tree_fingerprint(root / "catalogs") != cat_before,
    }
    return dict(redact_payload_values(payload, redact_pii=True))


__all__ = [
    "all_worktrees_cleaned",
    "blocked_worktree_result",
    "finalize_worktree_merge",
    "route_task_graph_wave",
]
