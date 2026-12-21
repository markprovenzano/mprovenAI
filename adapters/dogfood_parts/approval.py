"""Cross-model diff review finalization for the dogfood builder loop.

Keeps checker agreement, dry-run rollback, and the UI-ready result payload in one
helper so the attempt loop stays focused on patch, verify, and claim checks.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from adapters.dogfood_parts.budget_state import attach_dogfood_budget, budget_halt_summary
from adapters.dogfood_parts.external_workspace import (
    _supports_keyword,
    merge_supported_checker_kwargs,
)
from adapters.dogfood_parts.external_workspace import (
    build_dogfood_result as _build_result,
)
from adapters.dogfood_parts.patcher import rollback_workspace_snapshot
from adapters.model_check import run_drafter_checker_gate_loop

CheckerLoopRunner = Callable[..., Mapping[str, Any]]


def _resolve_checker_outcome(
    agreement: str, changed: list[str], diff_text: str, snapshot: Any, *, dry_run: bool
) -> tuple[str, str, bool, list[str], str]:
    """Map checker agreement and dry-run flag into status, message, rollback, files, and diff."""
    if agreement == "agreed":
        if dry_run:
            rollback_workspace_snapshot(snapshot)
        tail = " and rolled back" if dry_run else ""
        lead = "Dry-run patch" if dry_run else "Patch"
        msg = f"{lead} verified ({len(changed)} file(s)){tail}; awaiting explicit human approval."
        return "ready_for_approval", msg, dry_run, changed, diff_text
    rollback_workspace_snapshot(snapshot)
    if agreement == "disagreement_flagged":
        msg = (
            "Deterministic checks passed; diff review requested changes and rolled back "
            "the workspace for human review."
        )
        return "disagreement_flagged", msg, True, [], diff_text
    msg = "Cross-model diff review blocked the candidate patch; workspace rolled back."
    return "blocked", msg, True, [], ""


def finalize_dogfood_review(state: Mapping[str, Any], cfg: Mapping[str, Any]) -> dict[str, Any]:
    """Delegate cross-model diff verification to ``run_drafter_checker_gate_loop``."""
    runner: CheckerLoopRunner = cfg["checker_loop_runner"] or run_drafter_checker_gate_loop
    changed, diff_text = list(state["changed_files"]), str(state["diff_summary"])
    verif = state["last_verification"]
    shared = {
        "verification": verif,
        "dry_run": bool(cfg["dry_run"]),
        "external_workspace": bool(cfg.get("external_workspace", False)),
    }
    max_attempts = cfg["max_attempts"]
    tracker = cfg.get("budget_tracker")
    if tracker is not None and not tracker.check_before_call().allowed:
        rollback_workspace_snapshot(state.get("snapshot"))
        return attach_dogfood_budget(
            _build_result(
                "halted",
                budget_halt_summary(tracker),
                state["attempts"],
                max_attempts,
                rolled_back=True,
                **shared,
            ),
            tracker,
        )
    diff_input = (
        f"Goal:\n{str(cfg['task_prompt']).strip()}\n\nChanged files:\n{', '.join(changed)}\n\n"
        f"Verification:\n{verif.get('summary', '')}\n\nUnified diff:\n{diff_text}"
    )
    extra_call: dict[str, Any] = {
        "harness_id": cfg["harness_id"],
        "step_name": "dogfood_diff_review",
        "checker_prompt": "Inspect diff and verification summary for mismatches or issues.",
        **cfg["model_cfg"],
    }
    if tracker is not None and _supports_keyword(runner, "budget_tracker"):
        extra_call["budget_tracker"] = tracker
    call_kwargs = merge_supported_checker_kwargs(
        runner, extra_call, cfg.get("anchored_catalogs", {})
    )
    try:
        prompt = "Review the verified workspace diff against the atomic slice goal for alignment."
        gate = dict(runner(prompt, diff_input, **call_kwargs))
    except Exception as exc:
        rollback_workspace_snapshot(state.get("snapshot"))
        detail = f"{type(exc).__name__}: {exc}" if str(exc).strip() else type(exc).__name__
        msg = f"Cross-model diff review halted ({detail}); workspace rolled back cleanly."
        return _build_result(
            "blocked", msg, state["attempts"], max_attempts, rolled_back=True, **shared
        )
    g_map, routing, metrics = gate.get("gates"), gate.get("routing"), gate.get("metrics")
    verdict: dict[str, Any] = {
        "status": str(gate.get("status", "blocked")),
        "agreement_status": str(gate.get("agreement_status", "blocked")),
        "agreement_summary": str(gate.get("agreement_summary", "")),
        "gates_passed": isinstance(g_map, Mapping) and bool(g_map.get("passed", False)),
        "routing": dict(routing) if isinstance(routing, Mapping) else {},
        "metrics": dict(metrics) if isinstance(metrics, Mapping) else {},
        "rl_trajectory_record": gate.get("rl_trajectory_record"),
    }
    if tracker is not None and tracker.halted:
        rollback_workspace_snapshot(state.get("snapshot"))
        return attach_dogfood_budget(
            _build_result(
                "halted",
                budget_halt_summary(tracker),
                state["attempts"],
                max_attempts,
                checker_verdict=verdict,
                rolled_back=True,
                **shared,
            ),
            tracker,
        )
    status, msg, rolled, out_files, out_diff = _resolve_checker_outcome(
        verdict["agreement_status"],
        changed,
        diff_text,
        state.get("snapshot"),
        dry_run=shared["dry_run"],
    )
    return attach_dogfood_budget(
        _build_result(
            status,
            msg,
            state["attempts"],
            max_attempts,
            changed_files=out_files,
            checker_verdict=verdict,
            rolled_back=rolled,
            diff_preview=out_diff,
            **shared,
        ),
        tracker,
    )


__all__ = ["finalize_dogfood_review"]
