"""Catalog-governed bounded DAG task-graph policy, validation, and wave planning."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks.shard_loader import load_catalog_payload
from mprovenAI.harness.policy.constants import LOOP_TOPOLOGIES_CATALOG_PATH

VALID_WORKSPACE_MODES: frozenset[str] = frozenset(
    {"git_worktree", "ephemeral_copy", "git_worktree_with_copy_fallback"}
)


@dataclass(frozen=True)
class TaskGraphPolicy:
    """Declarative caps, workspace isolation mode, and fail-closed rules for DAG execution."""

    max_graph_nodes: int
    max_parallel_nodes: int
    max_graph_depth: int
    isolated_workspace_mode: str
    enforce_disjoint_write_paths: bool
    merge_policy: str
    rollback_on_node_failure: bool
    cleanup_worktrees_on_exit: bool
    distinct_lineage_review_required: bool


def _pos_int(raw: Any) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        return None
    return raw


def parse_task_graph_policy(raw: Mapping[str, Any] | None) -> TaskGraphPolicy | None:
    """Parse a catalog ``task_graph_policy`` mapping when every required field is valid."""
    if not isinstance(raw, Mapping):
        return None
    ints = (
        _pos_int(raw.get("max_graph_nodes")),
        _pos_int(raw.get("max_parallel_nodes")),
        _pos_int(raw.get("max_graph_depth")),
    )
    mode = str(raw.get("isolated_workspace_mode") or "").strip()
    merge = str(raw.get("merge_policy") or "").strip()
    bools = (
        raw.get("enforce_disjoint_write_paths"),
        raw.get("rollback_on_node_failure"),
        raw.get("cleanup_worktrees_on_exit"),
        raw.get("distinct_lineage_review_required"),
    )
    if (
        any(item is None for item in ints)
        or mode not in VALID_WORKSPACE_MODES
        or merge != "fail_closed_on_conflict"
        or any(not isinstance(flag, bool) for flag in bools)
    ):
        return None
    return TaskGraphPolicy(
        max_graph_nodes=int(ints[0] or 1),
        max_parallel_nodes=int(ints[1] or 1),
        max_graph_depth=int(ints[2] or 1),
        isolated_workspace_mode=mode,
        enforce_disjoint_write_paths=bool(bools[0]),
        merge_policy=merge,
        rollback_on_node_failure=bool(bools[1]),
        cleanup_worktrees_on_exit=bool(bools[2]),
        distinct_lineage_review_required=bool(bools[3]),
    )


def load_task_graph_policy(
    catalog: Mapping[str, Any] | None = None,
    *,
    catalog_path: Path | None = None,
) -> TaskGraphPolicy | None:
    """Load ``task_graph_policy`` from ``catalogs/loop_topologies.json``."""
    doc = catalog
    if doc is None:
        loaded, err = load_catalog_payload(catalog_path or LOOP_TOPOLOGIES_CATALOG_PATH)
        doc = loaded if err is None and isinstance(loaded, Mapping) else {}
    raw = doc.get("task_graph_policy") if isinstance(doc, Mapping) else None
    return parse_task_graph_policy(raw if isinstance(raw, Mapping) else None)


def normalize_write_path(raw: str) -> str | None:
    """Normalize a relative workspace write path, returning None on traversal or protected paths."""
    cleaned = str(raw or "").strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("/") or ":" in cleaned.split("/", 1)[0]:
        return None
    parts = [part for part in cleaned.split("/") if part]
    if not parts or any(part in {".", ".."} for part in parts) or parts[0] == ".git":
        return None
    return "/".join(parts)


def _extract_raw_nodes(graph: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = graph.get("nodes")
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [item for item in raw if isinstance(item, Mapping)]


def _normalize_node(
    raw: Mapping[str, Any], *, parent_goal_id: str, default_reason: str
) -> tuple[dict[str, Any] | None, str | None]:
    nid = str(raw.get("node_id") or raw.get("slice_id") or "").strip()
    if not nid:
        return None, "invalid_node_id"
    raw_deps = raw.get("depends_on") or ()
    deps = (
        [str(item).strip() for item in raw_deps if str(item).strip()]
        if isinstance(raw_deps, Sequence) and not isinstance(raw_deps, str | bytes)
        else []
    )
    raw_paths = raw.get("write_paths") if "write_paths" in raw else raw.get("target_files") or ()
    write_paths: list[str] = []
    if isinstance(raw_paths, Sequence) and not isinstance(raw_paths, str | bytes):
        for item in raw_paths:
            norm = normalize_write_path(str(item))
            if norm is None:
                return None, "invalid_write_path"
            if norm not in write_paths:
                write_paths.append(norm)
    reason = str(raw.get("spawn_reason") or default_reason).strip() or default_reason
    task_class = str(raw.get("task_class") or "standard").strip() or "standard"
    return {
        "node_id": nid,
        "parent_goal_id": parent_goal_id,
        "spawn_reason": reason,
        "depends_on": list(dict.fromkeys(deps)),
        "write_paths": write_paths,
        "task_class": task_class,
        "depth": 1,
        "status": "pending",
    }, None


def _validate_disjoint_write_paths(nodes: Sequence[Mapping[str, Any]]) -> str | None:
    owners: dict[str, str] = {}
    for node in nodes:
        nid = str(node["node_id"])
        for path in node.get("write_paths") or ():
            if path in owners and owners[path] != nid:
                return "overlapping_write_paths"
            owners[path] = nid
    return None


def _validate_dependencies(by_id: Mapping[str, Mapping[str, Any]]) -> str | None:
    for nid, node in by_id.items():
        for dep in node.get("depends_on") or ():
            if dep == nid:
                return "cycle_detected"
            if dep not in by_id:
                return "unknown_dependency"
    return None


def _build_dependency_graph(
    by_id: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, int], dict[str, list[str]]]:
    in_degree = {nid: len(node["depends_on"]) for nid, node in by_id.items()}
    dependents: dict[str, list[str]] = {nid: [] for nid in by_id}
    for nid, node in by_id.items():
        for dep in node["depends_on"]:
            dependents[dep].append(nid)
    return in_degree, dependents


def _chunk_ready_wave(
    ready: Sequence[str], by_id: Mapping[str, dict[str, Any]], cap: int
) -> list[list[dict[str, Any]]]:
    return [
        [dict(by_id[nid]) for nid in ready[start : start + cap]]
        for start in range(0, len(ready), cap)
    ]


def _build_topological_waves(
    by_id: Mapping[str, dict[str, Any]], policy: TaskGraphPolicy
) -> tuple[list[list[dict[str, Any]]], str | None]:
    in_degree, dependents = _build_dependency_graph(by_id)
    remaining = set(by_id)
    waves: list[list[dict[str, Any]]] = []
    level = 0
    while remaining:
        ready = sorted(nid for nid in remaining if in_degree[nid] == 0)
        if not ready:
            return [], "cycle_detected"
        level += 1
        if level > policy.max_graph_depth:
            return [], "max_graph_depth"
        for nid in ready:
            by_id[nid]["depth"] = level
            remaining.remove(nid)
            for child in dependents[nid]:
                in_degree[child] -= 1
        waves.extend(_chunk_ready_wave(ready, by_id, policy.max_parallel_nodes))
    return waves, None


def _collect_normalized_nodes(
    raw_nodes: Sequence[Mapping[str, Any]],
    *,
    parent_goal_id: str,
    default_reason: str,
) -> tuple[dict[str, dict[str, Any]], str | None]:
    by_id: dict[str, dict[str, Any]] = {}
    for raw in raw_nodes:
        node, err = _normalize_node(
            raw, parent_goal_id=parent_goal_id, default_reason=default_reason
        )
        if err is not None or node is None:
            return {}, err or "invalid_node_id"
        if node["node_id"] in by_id:
            return {}, "duplicate_node_id"
        by_id[node["node_id"]] = node
    return by_id, None


def _check_graph_bounds(
    raw_nodes: Sequence[Mapping[str, Any]], policy: TaskGraphPolicy, cycle_budget: int | None
) -> str | None:
    if not raw_nodes:
        return "empty_task_graph"
    if len(raw_nodes) > policy.max_graph_nodes:
        return "max_graph_nodes"
    if cycle_budget is not None and len(raw_nodes) > cycle_budget:
        return "cycle_budget"
    return None


def plan_bounded_task_graph(
    graph: Mapping[str, Any],
    policy: TaskGraphPolicy,
    *,
    cycle_budget: int | None = None,
) -> tuple[list[list[dict[str, Any]]], str | None]:
    """Validate a DAG and group nodes into bounded topological execution waves."""
    raw_nodes = _extract_raw_nodes(graph)
    if bound_err := _check_graph_bounds(raw_nodes, policy, cycle_budget):
        return [], bound_err
    parent_goal_id = str(graph.get("parent_goal_id") or "parent-goal").strip() or "parent-goal"
    default_reason = str(graph.get("spawn_reason") or "task_graph_node").strip()
    by_id, norm_err = _collect_normalized_nodes(
        raw_nodes, parent_goal_id=parent_goal_id, default_reason=default_reason
    )
    if norm_err is not None:
        return [], norm_err
    dep_err = _validate_dependencies(by_id)
    if dep_err is None and policy.enforce_disjoint_write_paths:
        dep_err = _validate_disjoint_write_paths(list(by_id.values()))
    if dep_err is not None:
        return [], dep_err
    return _build_topological_waves(by_id, policy)


__all__ = [
    "VALID_WORKSPACE_MODES",
    "TaskGraphPolicy",
    "load_task_graph_policy",
    "normalize_write_path",
    "parse_task_graph_policy",
    "plan_bounded_task_graph",
]
