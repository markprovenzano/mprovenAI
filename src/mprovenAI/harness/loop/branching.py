"""Catalog-capped bounded branching policy, sub-loop records, and plan decomposition."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks.shard_loader import load_catalog_payload
from mprovenAI.harness.policy.constants import LOOP_TOPOLOGIES_CATALOG_PATH


@dataclass(frozen=True)
class BoundedBranchingPolicy:
    """Declarative caps and merge behavior for parent and child sub-loops."""

    max_spawn_depth: int
    max_parallel_subloops: int
    max_branch_depth: int
    max_branches_per_node: int
    max_total_subloops: int
    merge_policy: str
    rollback_on_branch_failure: bool
    distinct_lineage_review_required: bool


def _pos_int(raw: Any) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        return None
    return raw


def parse_bounded_branching_policy(raw: Mapping[str, Any] | None) -> BoundedBranchingPolicy | None:
    """Parse a catalog ``bounded_branching_policy`` mapping when every bound is present."""
    if not isinstance(raw, Mapping):
        return None
    ints = (
        _pos_int(raw.get("max_spawn_depth")),
        _pos_int(raw.get("max_parallel_subloops")),
        _pos_int(raw.get("max_branch_depth")),
        _pos_int(raw.get("max_branches_per_node")),
        _pos_int(raw.get("max_total_subloops")),
    )
    merge = str(raw.get("merge_policy") or "").strip()
    if any(item is None for item in ints) or merge != "fail_closed_on_conflict":
        return None
    rollback = raw.get("rollback_on_branch_failure")
    distinct = raw.get("distinct_lineage_review_required")
    if not isinstance(rollback, bool) or not isinstance(distinct, bool):
        return None
    return BoundedBranchingPolicy(
        max_spawn_depth=int(ints[0] or 1),
        max_parallel_subloops=int(ints[1] or 1),
        max_branch_depth=int(ints[2] or 1),
        max_branches_per_node=int(ints[3] or 1),
        max_total_subloops=int(ints[4] or 1),
        merge_policy=merge,
        rollback_on_branch_failure=rollback,
        distinct_lineage_review_required=distinct,
    )


def load_bounded_branching_policy(
    catalog: Mapping[str, Any] | None = None,
    *,
    catalog_path: Path | None = None,
) -> BoundedBranchingPolicy | None:
    """Load ``bounded_branching_policy`` from ``catalogs/loop_topologies.json``."""
    doc = catalog
    if doc is None:
        loaded, err = load_catalog_payload(catalog_path or LOOP_TOPOLOGIES_CATALOG_PATH)
        doc = loaded if err is None and isinstance(loaded, Mapping) else {}
    raw = doc.get("bounded_branching_policy") if isinstance(doc, Mapping) else None
    return parse_bounded_branching_policy(raw if isinstance(raw, Mapping) else None)


def depth_cap(policy: BoundedBranchingPolicy) -> int:
    """Return the tighter of spawn-depth and branch-depth catalog caps."""
    return min(policy.max_spawn_depth, policy.max_branch_depth)


def breadth_cap(policy: BoundedBranchingPolicy) -> int:
    """Return the tighter of parallel-subloop and branches-per-node catalog caps."""
    return min(policy.max_parallel_subloops, policy.max_branches_per_node)


def _slice_id(raw: Mapping[str, Any], index: int) -> str:
    return str(raw.get("slice_id") or raw.get("subloop_id") or f"slice-{index}").strip()


def build_subloop_record(
    raw: Mapping[str, Any],
    *,
    parent_goal_id: str,
    spawn_reason: str,
    depth: int,
    index: int,
) -> dict[str, Any]:
    """Build one sub-loop record carrying parent_goal_id and spawn_reason."""
    slice_id = _slice_id(raw, index)
    files = raw.get("target_files")
    targets = [str(item).strip() for item in files] if isinstance(files, list) else []
    reason = str(raw.get("spawn_reason") or spawn_reason).strip() or spawn_reason
    return {
        "subloop_id": slice_id,
        "slice_id": slice_id,
        "parent_goal_id": parent_goal_id,
        "spawn_reason": reason,
        "depth": depth,
        "target_files": [item for item in targets if item],
        "status": "pending",
    }


def _child_slices(raw: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    children = raw.get("slices") if "slices" in raw else raw.get("children")
    if not isinstance(children, list):
        return []
    return [item for item in children if isinstance(item, Mapping)]


def decompose_plan_into_subloops(
    plan: Mapping[str, Any],
    policy: BoundedBranchingPolicy,
    *,
    depth: int = 1,
    parent_goal_id: str | None = None,
    spawn_reason: str = "decompose_plan",
) -> tuple[list[dict[str, Any]], str | None]:
    """Decompose a plan into bounded sub-loop records or return a catalog-cap breach."""
    goal_id = str(parent_goal_id or plan.get("parent_goal_id") or "parent-goal").strip()
    reason = str(plan.get("spawn_reason") or spawn_reason).strip() or spawn_reason
    if depth > depth_cap(policy):
        return [], "max_spawn_depth"
    children = _child_slices(plan)
    if not children:
        record = build_subloop_record(
            plan, parent_goal_id=goal_id, spawn_reason=reason, depth=depth, index=1
        )
        return [record], None
    if len(children) > breadth_cap(policy):
        return [], "max_branches_per_node"
    records: list[dict[str, Any]] = []
    for index, child in enumerate(children, start=1):
        nested, err = decompose_plan_into_subloops(
            child,
            policy,
            depth=depth + (1 if _child_slices(child) else 0),
            parent_goal_id=goal_id,
            spawn_reason=str(child.get("spawn_reason") or reason),
        )
        if err:
            return [], err
        if _child_slices(child):
            records.extend(nested)
        else:
            records.append(
                build_subloop_record(
                    child, parent_goal_id=goal_id, spawn_reason=reason, depth=depth, index=index
                )
            )
        if len(records) > policy.max_total_subloops:
            return [], "max_total_subloops"
    return records, None


def cycle_budget_breach(
    records: Sequence[Mapping[str, Any]],
    policy: BoundedBranchingPolicy,
    *,
    cycle_budget: int | None = None,
) -> str | None:
    """Return a catalog or cycle-budget breach identifier when spawn counts exceed caps."""
    if len(records) > policy.max_total_subloops:
        return "max_total_subloops"
    if cycle_budget is not None and len(records) > cycle_budget:
        return "cycle_budget"
    return None


__all__ = [
    "BoundedBranchingPolicy",
    "breadth_cap",
    "build_subloop_record",
    "cycle_budget_breach",
    "decompose_plan_into_subloops",
    "depth_cap",
    "load_bounded_branching_policy",
    "parse_bounded_branching_policy",
]
