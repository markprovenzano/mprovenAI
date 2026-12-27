"""Headroom-aware bounded DAG task-graph execution across isolated ephemeral worktrees."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from adapters.pipeline_parts.receipt import catalog_tree_fingerprint
from adapters.pipeline_parts.task_graph_routing import (
    blocked_worktree_result,
    finalize_worktree_merge,
    route_task_graph_wave,
)
from adapters.pipeline_parts.worktree_bridge import (
    GitWorktreeRunner,
    cleanup_ephemeral_worktree,
    collect_worktree_file_deltas,
    create_ephemeral_worktree,
)
from adapters.quota_parts.admission import TelemetryAdmissionController
from mprovenAI.harness.loop.branch_merge import GateChecker
from mprovenAI.harness.loop.task_graph import (
    TaskGraphPolicy,
    load_task_graph_policy,
    plan_bounded_task_graph,
)
from mprovenAI.harness.loop.task_graph_exec import project_task_node_slice

WorktreeNodeExecutor = Callable[
    [Mapping[str, Any], Path, Mapping[str, Any], Mapping[str, Any]],
    Mapping[str, Any],
]


def _status_verified(raw_out: Mapping[str, Any], gate_checker: GateChecker | None) -> bool:
    if gate_checker is not None:
        return bool(gate_checker(raw_out))
    status = str(raw_out.get("status") or "").strip().lower()
    return status in {"ok", "verified", "passed"} or bool(raw_out.get("verified"))


def _run_isolated_node(  # noqa: PLR0913
    node: Mapping[str, Any],
    *,
    workspace_root: Path,
    parent_ledger: Mapping[str, Any],
    route_entry: Mapping[str, Any],
    node_executor: WorktreeNodeExecutor,
    policy: TaskGraphPolicy,
    gate_checker: GateChecker | None,
    allow_catalog_edits: bool,
    temp_root: Path | str | None,
    git_runner: GitWorktreeRunner | None,
) -> dict[str, Any]:
    node_id = str(node["node_id"])
    worktree = create_ephemeral_worktree(
        workspace_root,
        node_id=node_id,
        mode=policy.isolated_workspace_mode,
        temp_root=temp_root,
        git_runner=git_runner,
    )
    try:
        projected = project_task_node_slice(parent_ledger, node)
        raw_out = dict(node_executor(node, worktree.worktree_path, route_entry, projected))
        file_deltas, path_violations = collect_worktree_file_deltas(
            workspace_root,
            worktree.worktree_path,
            node.get("write_paths") or (),
            allow_catalog_edits=allow_catalog_edits,
        )
        raw_delta = raw_out.get("delta") if isinstance(raw_out.get("delta"), Mapping) else {}
        ledger_delta = dict(raw_delta.get("ledger") or {}) if isinstance(raw_delta, Mapping) else {}
        explicit_files = (
            dict(raw_delta.get("files") or {}) if isinstance(raw_delta, Mapping) else {}
        )
        ok = _status_verified(raw_out, gate_checker) and not path_violations
        return {
            "node_id": node_id,
            "verified": ok,
            "workspace_mode": worktree.workspace_mode,
            "worktree_path": str(worktree.worktree_path),
            "violations": path_violations,
            "delta": {"files": {**explicit_files, **file_deltas}, "ledger": ledger_delta},
            "routing": dict(route_entry),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "node_id": node_id,
            "verified": False,
            "workspace_mode": worktree.workspace_mode,
            "worktree_path": str(worktree.worktree_path),
            "violations": [f"node_exception:{type(exc).__name__}"],
            "delta": {"files": {}, "ledger": {}},
            "routing": dict(route_entry),
        }
    finally:
        if policy.cleanup_worktrees_on_exit:
            cleanup_ephemeral_worktree(worktree, git_runner=git_runner)


def _execute_wave_worktrees(  # noqa: PLR0913
    wave: Sequence[Mapping[str, Any]],
    *,
    routes_by_node: Mapping[str, Mapping[str, Any]],
    workspace_root: Path,
    parent_ledger: Mapping[str, Any],
    node_executor: WorktreeNodeExecutor,
    policy: TaskGraphPolicy,
    gate_checker: GateChecker | None,
    allow_catalog_edits: bool,
    temp_root: Path | str | None,
    git_runner: GitWorktreeRunner | None,
) -> list[dict[str, Any]]:
    def _invoke(node: Mapping[str, Any]) -> dict[str, Any]:
        return _run_isolated_node(
            node,
            workspace_root=workspace_root,
            parent_ledger=parent_ledger,
            route_entry=routes_by_node.get(str(node["node_id"]), {}),
            node_executor=node_executor,
            policy=policy,
            gate_checker=gate_checker,
            allow_catalog_edits=allow_catalog_edits,
            temp_root=temp_root,
            git_runner=git_runner,
        )

    workers = max(1, min(len(wave), policy.max_parallel_nodes))
    if workers == 1:
        return [_invoke(node) for node in wave]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return [fut.result() for fut in [pool.submit(_invoke, node) for node in wave]]


def _first_wave_failure(wave_results: Sequence[Mapping[str, Any]]) -> str | None:
    if not any(not item["verified"] for item in wave_results):
        return None
    for item in wave_results:
        for violation in item.get("violations") or ():
            text = str(violation)
            if text.startswith(("protected_path:", "undeclared_write:")):
                return text
    return "node_verification_failed"


def _run_all_waves(  # noqa: PLR0913
    waves: Sequence[Sequence[Mapping[str, Any]]],
    *,
    root: Path,
    parent: Mapping[str, Any],
    policy: TaskGraphPolicy,
    route_kwargs: Mapping[str, Any],
    exec_kwargs: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    all_routes: list[dict[str, Any]] = []
    all_results: list[dict[str, Any]] = []
    for wave in waves:
        wave_routes = route_task_graph_wave(wave, policy=policy, **route_kwargs)
        all_routes.extend(wave_routes)
        wave_results = _execute_wave_worktrees(
            wave,
            routes_by_node={str(row["node_id"]): row for row in wave_routes},
            workspace_root=root,
            parent_ledger=parent,
            policy=policy,
            **exec_kwargs,
        )
        all_results.extend(wave_results)
        fail_reason = _first_wave_failure(wave_results)
        if fail_reason is not None and policy.rollback_on_node_failure:
            return all_routes, all_results, fail_reason
    return all_routes, all_results, None


def run_task_graph_in_worktrees(  # noqa: PLR0913
    graph: Mapping[str, Any],
    *,
    workspace_root: Path | str,
    ledger: Mapping[str, Any],
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    ready_slot_ids: Sequence[str],
    admission: TelemetryAdmissionController,
    node_executor: WorktreeNodeExecutor,
    policy: TaskGraphPolicy | None = None,
    gate_checker: GateChecker | None = None,
    cycle_budget: int | None = None,
    harness_id: str = "dev",
    feedback: Mapping[str, Any] | None = None,
    analytics_db_path: Path | str | None = None,
    quota_state: Mapping[str, Any] | None = None,
    harnesses_catalog: Mapping[str, Any] | None = None,
    loaded_local_models: Collection[str] | None = None,
    dry_run: bool = False,
    allow_catalog_edits: bool = False,
    temp_root: Path | str | None = None,
    git_runner: GitWorktreeRunner | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Run a bounded DAG across isolated worktrees, merge atomically, and clean up."""
    root, parent = Path(workspace_root).resolve(), dict(ledger)
    cat_before = catalog_tree_fingerprint(root / "catalogs")
    active, stages = policy or load_task_graph_policy(), ["plan_graph"]
    if active is None:
        return blocked_worktree_result(
            parent_ledger=parent,
            waves=(),
            node_results=(),
            routes=(),
            reason="missing_task_graph_policy",
            stages=stages,
            catalogs_mutated=False,
        )
    waves, breach = plan_bounded_task_graph(graph, active, cycle_budget=cycle_budget)
    if breach is not None:
        return blocked_worktree_result(
            parent_ledger=parent,
            waves=waves,
            node_results=(),
            routes=(),
            reason=breach,
            stages=stages,
            catalogs_mutated=False,
        )
    stages.append("execute_waves")
    route_kwargs: dict[str, Any] = {
        "models_catalog": models_catalog,
        "ready_slot_ids": ready_slot_ids,
        "admission": admission,
        "harness_id": harness_id,
        "feedback": feedback,
        "analytics_db_path": analytics_db_path,
        "quota_state": quota_state,
        "harnesses_catalog": harnesses_catalog,
        "loaded_local_models": loaded_local_models,
        "now": now,
    }
    exec_kwargs: dict[str, Any] = {
        "node_executor": node_executor,
        "gate_checker": gate_checker,
        "allow_catalog_edits": allow_catalog_edits,
        "temp_root": temp_root,
        "git_runner": git_runner,
    }
    all_routes, all_results, fail_reason = _run_all_waves(
        waves,
        root=root,
        parent=parent,
        policy=active,
        route_kwargs=route_kwargs,
        exec_kwargs=exec_kwargs,
    )
    if fail_reason is not None:
        return blocked_worktree_result(
            parent_ledger=parent,
            waves=waves,
            node_results=all_results,
            routes=all_routes,
            reason=fail_reason,
            stages=[*stages, "rollback"],
            catalogs_mutated=catalog_tree_fingerprint(root / "catalogs") != cat_before,
        )
    return finalize_worktree_merge(
        root=root,
        cat_before=cat_before,
        parent=parent,
        waves=waves,
        all_results=all_results,
        all_routes=all_routes,
        active=active,
        stages=stages,
        dry_run=dry_run,
        allow_catalog_edits=allow_catalog_edits,
    )


__all__ = [
    "WorktreeNodeExecutor",
    "route_task_graph_wave",
    "run_task_graph_in_worktrees",
]
