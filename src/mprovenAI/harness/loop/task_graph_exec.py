"""Pure-Python stateless bounded DAG execution, conflict detection, and atomic rollback."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from mprovenAI.harness.loop.branch_merge import GateChecker, rollback_parent_step
from mprovenAI.harness.loop.task_graph import (
    TaskGraphPolicy,
    load_task_graph_policy,
    normalize_write_path,
    plan_bounded_task_graph,
)
from mprovenAI.projection.project import project_ledger_slice

TaskNodeRunner = Callable[[Mapping[str, Any], Mapping[str, Any]], Mapping[str, Any]]


def _extract_deltas(output: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    raw = output.get("delta") if isinstance(output.get("delta"), Mapping) else output
    files = raw.get("files") if isinstance(raw, Mapping) else None
    ledger = raw.get("ledger") if isinstance(raw, Mapping) else None
    file_map = dict(files) if isinstance(files, Mapping) else {}
    ledger_map = dict(ledger) if isinstance(ledger, Mapping) else {}
    return file_map, ledger_map


def _merge_map(
    target: dict[str, Any], incoming: Mapping[str, Any], conflicts: list[str], prefix: str
) -> None:
    for key, value in incoming.items():
        name = str(key)
        if name in target and target[name] != value:
            conflicts.append(f"{prefix}:{name}")
            continue
        target[name] = value


def merge_task_graph_deltas(
    outputs: Sequence[Mapping[str, Any]],
    policy: TaskGraphPolicy,
) -> tuple[dict[str, Any], list[str]]:
    """Merge verified DAG node file and Ledger deltas fail-closed on conflict."""
    files: dict[str, Any] = {}
    ledger: dict[str, Any] = {}
    conflicts: list[str] = []
    for output in outputs:
        file_map, ledger_map = _extract_deltas(output)
        norm_files: dict[str, Any] = {}
        for raw_path, content in file_map.items():
            clean = normalize_write_path(str(raw_path))
            if clean is None:
                conflicts.append(f"invalid_path:{raw_path}")
                continue
            norm_files[clean] = content
        _merge_map(files, norm_files, conflicts, "file")
        _merge_map(ledger, ledger_map, conflicts, "ledger")
    merged = {"files": files, "ledger": ledger, "merge_policy": policy.merge_policy}
    if conflicts and policy.merge_policy == "fail_closed_on_conflict":
        return merged, conflicts
    return merged, []


def _node_write_scope_error(node: Mapping[str, Any], output: Mapping[str, Any]) -> str | None:
    declared = {str(item) for item in (node.get("write_paths") or ()) if str(item)}
    file_map, _ = _extract_deltas(output)
    for raw_path in file_map:
        clean = normalize_write_path(str(raw_path))
        if clean is None:
            return "invalid_write_path"
        if declared and clean not in declared:
            return "write_path_scope_violation"
    return None


def _node_verified(output: Mapping[str, Any], gate_checker: GateChecker | None) -> bool:
    if gate_checker is not None:
        return bool(gate_checker(output))
    status = str(output.get("status") or "").strip().lower()
    return status in {"ok", "verified", "passed"} or bool(output.get("verified"))


def project_task_node_slice(
    ledger: Mapping[str, Any],
    node: Mapping[str, Any],
    completed_deps: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Project a minimal Ledger slice and optional dependency handoffs for one DAG node."""
    step = str(node.get("node_id") or "task-node")
    projected = project_ledger_slice(ledger, step, include_fields=("phase", "artifacts"))
    dep_ids = [str(item) for item in (node.get("depends_on") or ()) if str(item)]
    deps = completed_deps or {}
    if dep_ids:
        projected["dependency_outputs"] = {dep: dict(deps[dep]) for dep in dep_ids if dep in deps}
    return projected


def _blocked_graph_result(  # noqa: PLR0913
    *,
    parent_ledger: Mapping[str, Any],
    waves: Sequence[Sequence[Mapping[str, Any]]],
    nodes: Sequence[Mapping[str, Any]],
    reason: str,
    stages: Sequence[str],
    conflicts: Sequence[str] = (),
) -> dict[str, Any]:
    return {
        "status": "blocked",
        "final_state": "BLOCKED",
        "reason": reason,
        "conflicts": list(conflicts),
        "stages_executed": list(stages),
        "waves": [[str(item["node_id"]) for item in wave] for wave in waves],
        "peak_parallelism": max((len(wave) for wave in waves), default=0),
        "nodes": [dict(item) for item in nodes],
        "merged_delta": {"files": {}, "ledger": {}},
        "ledger": rollback_parent_step(parent_ledger),
        "rolled_back": True,
        "catalogs_mutated": False,
    }


def _execute_waves(  # noqa: PLR0913
    waves: Sequence[Sequence[Mapping[str, Any]]],
    *,
    parent: Mapping[str, Any],
    node_runner: TaskNodeRunner,
    policy: TaskGraphPolicy,
    gate_checker: GateChecker | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    outputs: list[dict[str, Any]] = []
    recorded: list[dict[str, Any]] = []
    completed: dict[str, dict[str, Any]] = {}
    for wave in waves:
        for node in wave:
            projected = project_task_node_slice(parent, node, completed)
            raw = dict(node_runner(node, projected))
            scope_err = _node_write_scope_error(node, raw)
            ok = scope_err is None and _node_verified(raw, gate_checker)
            recorded.append({**node, "status": "verified" if ok else "failed"})
            if not ok:
                if policy.rollback_on_node_failure:
                    return outputs, recorded, scope_err or "node_verification_failed"
                continue
            outputs.append(raw)
            completed[str(node["node_id"])] = {
                "status": "verified",
                "files": sorted(_extract_deltas(raw)[0]),
            }
    return outputs, recorded, None


def run_bounded_task_graph(  # noqa: PLR0913
    graph: Mapping[str, Any],
    *,
    ledger: Mapping[str, Any],
    node_runner: TaskNodeRunner,
    policy: TaskGraphPolicy | None = None,
    gate_checker: GateChecker | None = None,
    cycle_budget: int | None = None,
) -> dict[str, Any]:
    """Plan and run a bounded DAG in topological waves with fail-closed merge and rollback."""
    parent = dict(ledger)
    active = policy or load_task_graph_policy()
    stages = ["plan_graph"]
    if active is None:
        return _blocked_graph_result(
            parent_ledger=parent,
            waves=(),
            nodes=(),
            reason="missing_task_graph_policy",
            stages=stages,
        )
    waves, breach = plan_bounded_task_graph(graph, active, cycle_budget=cycle_budget)
    if breach is not None:
        return _blocked_graph_result(
            parent_ledger=parent, waves=waves, nodes=(), reason=breach, stages=stages
        )
    stages.append("execute_waves")
    outputs, recorded, exec_err = _execute_waves(
        waves, parent=parent, node_runner=node_runner, policy=active, gate_checker=gate_checker
    )
    if exec_err is not None:
        return _blocked_graph_result(
            parent_ledger=parent,
            waves=waves,
            nodes=recorded,
            reason=exec_err,
            stages=[*stages, "rollback"],
        )
    stages.append("merge")
    merged, conflicts = merge_task_graph_deltas(outputs, active)
    if conflicts:
        return _blocked_graph_result(
            parent_ledger=parent,
            waves=waves,
            nodes=recorded,
            reason="conflicting_delta",
            stages=[*stages, "rollback"],
            conflicts=conflicts,
        )
    next_ledger = {**parent, **dict(merged.get("ledger") or {})}
    return {
        "status": "ok",
        "final_state": "ADVANCED",
        "reason": "merged",
        "conflicts": [],
        "stages_executed": stages,
        "waves": [[str(item["node_id"]) for item in wave] for wave in waves],
        "peak_parallelism": max((len(wave) for wave in waves), default=0),
        "nodes": recorded,
        "merged_delta": merged,
        "ledger": next_ledger,
        "rolled_back": False,
        "catalogs_mutated": False,
    }


__all__ = [
    "TaskNodeRunner",
    "merge_task_graph_deltas",
    "project_task_node_slice",
    "run_bounded_task_graph",
]
