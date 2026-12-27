"""Deterministic merge, conflict detection, and atomic parent-step rollback."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from typing import Any

from mprovenAI.harness.loop.branching import (
    BoundedBranchingPolicy,
    cycle_budget_breach,
    decompose_plan_into_subloops,
    load_bounded_branching_policy,
)
from mprovenAI.projection.project import project_ledger_slice

BranchRunner = Callable[[Mapping[str, Any], Mapping[str, Any]], Mapping[str, Any]]
GateChecker = Callable[[Mapping[str, Any]], bool]


def rollback_parent_step(parent_ledger: Mapping[str, Any]) -> dict[str, Any]:
    """Return a restored parent Ledger snapshot after a failed or conflicting branch."""
    return deepcopy(dict(parent_ledger))


def _delta_maps(output: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    raw = output.get("delta") if isinstance(output.get("delta"), Mapping) else output
    files = raw.get("files") if isinstance(raw, Mapping) else None
    ledger = raw.get("ledger") if isinstance(raw, Mapping) else None
    file_map = dict(files) if isinstance(files, Mapping) else {}
    ledger_map = dict(ledger) if isinstance(ledger, Mapping) else {}
    return file_map, ledger_map


def _merge_maps(
    target: dict[str, Any], incoming: Mapping[str, Any], conflicts: list[str], prefix: str
) -> None:
    for key, value in incoming.items():
        name = str(key)
        if name in target and target[name] != value:
            conflicts.append(f"{prefix}:{name}")
            continue
        target[name] = value


def merge_branch_deltas(
    outputs: Sequence[Mapping[str, Any]],
    policy: BoundedBranchingPolicy,
) -> tuple[dict[str, Any], list[str]]:
    """Merge verified branch file and Ledger deltas, recording fail-closed conflicts."""
    files: dict[str, Any] = {}
    ledger: dict[str, Any] = {}
    conflicts: list[str] = []
    for output in outputs:
        file_map, ledger_map = _delta_maps(output)
        _merge_maps(files, file_map, conflicts, "file")
        _merge_maps(ledger, ledger_map, conflicts, "ledger")
    merged = {"files": files, "ledger": ledger, "merge_policy": policy.merge_policy}
    if conflicts and policy.merge_policy == "fail_closed_on_conflict":
        return merged, conflicts
    return merged, []


def _project_branch(ledger: Mapping[str, Any], record: Mapping[str, Any]) -> dict[str, Any]:
    step = str(record.get("slice_id") or "branch")
    return project_ledger_slice(ledger, step, include_fields=("phase", "artifacts"))


def _branch_verified(output: Mapping[str, Any], gate_checker: GateChecker | None) -> bool:
    if gate_checker is not None:
        return bool(gate_checker(output))
    status = str(output.get("status") or "").strip().lower()
    return status in {"ok", "verified", "passed"} or bool(output.get("verified"))


def _blocked_result(
    *,
    parent_ledger: Mapping[str, Any],
    records: Sequence[Mapping[str, Any]],
    reason: str,
    stages: Sequence[str],
) -> dict[str, Any]:
    return {
        "status": "blocked",
        "final_state": "BLOCKED",
        "reason": reason,
        "stages_executed": list(stages),
        "subloops": [dict(item) for item in records],
        "merged_delta": {"files": {}, "ledger": {}},
        "ledger": rollback_parent_step(parent_ledger),
        "rolled_back": True,
        "catalogs_mutated": False,
    }


def run_bounded_branching_subloops(  # noqa: PLR0913
    plan: Mapping[str, Any],
    *,
    ledger: Mapping[str, Any],
    branch_runner: BranchRunner,
    policy: BoundedBranchingPolicy | None = None,
    gate_checker: GateChecker | None = None,
    cycle_budget: int | None = None,
) -> dict[str, Any]:
    """Run catalog-capped sub-loops, merge verified deltas, and roll back on failure."""
    parent = dict(ledger)
    active = policy or load_bounded_branching_policy()
    stages = ["decompose"]
    if active is None:
        return _blocked_result(
            parent_ledger=parent, records=(), reason="missing_branching_policy", stages=stages
        )
    records, breach = decompose_plan_into_subloops(plan, active)
    budget_hit = cycle_budget_breach(records, active, cycle_budget=cycle_budget)
    if breach or budget_hit:
        return _blocked_result(
            parent_ledger=parent,
            records=records,
            reason=str(breach or budget_hit),
            stages=stages,
        )
    stages.append("run_branches")
    outputs: list[dict[str, Any]] = []
    verified_records: list[dict[str, Any]] = []
    for record in records:
        projected = _project_branch(parent, record)
        raw = dict(branch_runner(record, projected))
        ok = _branch_verified(raw, gate_checker)
        updated = {**record, "status": "verified" if ok else "failed"}
        verified_records.append(updated)
        if not ok:
            if active.rollback_on_branch_failure:
                return _blocked_result(
                    parent_ledger=parent,
                    records=verified_records,
                    reason="branch_verification_failed",
                    stages=[*stages, "rollback"],
                )
            continue
        outputs.append(raw)
    stages.append("merge")
    merged, conflicts = merge_branch_deltas(outputs, active)
    if conflicts:
        return _blocked_result(
            parent_ledger=parent,
            records=verified_records,
            reason="conflicting_delta",
            stages=[*stages, "rollback"],
        )
    next_ledger = {**parent, **dict(merged.get("ledger") or {})}
    return {
        "status": "ok",
        "final_state": "ADVANCED",
        "reason": "merged",
        "stages_executed": stages,
        "subloops": verified_records,
        "merged_delta": merged,
        "ledger": next_ledger,
        "rolled_back": False,
        "catalogs_mutated": False,
    }


__all__ = [
    "BranchRunner",
    "GateChecker",
    "merge_branch_deltas",
    "rollback_parent_step",
    "run_bounded_branching_subloops",
]
