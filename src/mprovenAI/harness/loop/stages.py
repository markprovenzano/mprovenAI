"""Post-invoke harness stages and the canonical stage handler registry."""

import json
from collections.abc import (
    Callable,
    Mapping,
)
from typing import Any

from mprovenAI.harness.gates import evaluate_gate_ratchet
from mprovenAI.harness.loop.context import _StepContext
from mprovenAI.harness.loop.invoke import _stage_invoke_handler
from mprovenAI.harness.loop.pre_call import (
    _stage_load_state,
    _stage_pre_call_gates,
    _stage_project_context,
)
from mprovenAI.harness.loop.records import (
    _capture_roadblock,
    _emit_step_trajectory,
    _record_gate_outcome,
)
from mprovenAI.harness.loop.sequence import compute_step_reward
from mprovenAI.harness.loop.state import _build_candidate_ledger
from mprovenAI.harness.loop.usage import _finalize_usage_snapshot
from mprovenAI.harness.runtime_policy import (
    apply_roadblock_persistence_to_ledger,
    evaluate_post_call_catalog_gates,
)
from mprovenAI.harness.validate import validate_ledger_state


def _stage_adversarial_review(ctx: _StepContext) -> str | None:
    """Run optional disagreeable-harness adversarial challenge ahead of post-call commit."""
    review_input: dict[str, Any] = {
        "harness_id": ctx.profile["harness_id"],
        "step_name": ctx.step_name,
        "delta": ctx.delta,
        "goal": dict(ctx.goal) if isinstance(ctx.goal, Mapping) else {},
    }
    if ctx.adversarial_reviewer is None:
        ctx.adversarial_outcome = {
            "status": "passed",
            "challenge": "deterministic baseline adversarial check passed",
        }
        return None

    outcome = ctx.adversarial_reviewer(review_input)
    if isinstance(outcome, bool):
        ctx.adversarial_outcome = {"status": "passed" if outcome else "challenged"}
        if outcome:
            return None
        reason = "adversarial_review failed: challenge rejected candidate delta"
    elif isinstance(outcome, Mapping):
        ctx.adversarial_outcome = dict(outcome)
        if outcome.get("approved") is False or outcome.get("status") == "blocked":
            detail = str(outcome.get("reason", "challenge rejected candidate delta"))
            reason = f"adversarial_review failed: {detail}"
        else:
            return None
    else:
        reason = "adversarial_review failed: invalid reviewer response"

    ctx.last_gate_id = "disagreeable_harness_check"
    ctx.last_failure_id = "hallucination"
    if "hallucination" not in ctx.failure_ids:
        ctx.failure_ids.append("hallucination")
    ctx.last_retryable = True
    ctx.last_failure_policy_id = "adversarial_disagreement_escalation"
    return reason


def _capture_delta_disagreements(ctx: _StepContext) -> None:
    """Capture structured disagreement_flags emitted on a passing delta into roadblocks."""
    if not isinstance(ctx.delta, Mapping):
        return
    flags = ctx.delta.get("disagreement_flags")
    if not isinstance(flags, list) or not flags:
        return
    for flag in flags:
        if not isinstance(flag, Mapping):
            continue
        summary = str(flag.get("summary", "Surfaced step disagreement.")).strip()
        flag_source = str(flag.get("source", "adversarial_review")).strip()
        _capture_roadblock(
            ctx,
            source=flag_source,
            stage="post_call_gates",
            summary=summary,
        )
    if ctx.new_state is not None:
        log_ref = (
            str(ctx.resolved_roadblock_log_path)
            if ctx.resolved_roadblock_log_path is not None
            else None
        )
        ctx.new_state = apply_roadblock_persistence_to_ledger(
            ctx.new_state,
            ctx.roadblocks,
            policy=ctx.roadblock_policy,
            log_ref=log_ref,
        )


def _stage_post_call_gates(ctx: _StepContext) -> str | None:
    """Validate candidate delta, dynamic post_call catalog gates, failures, and Ledger state."""
    if ctx.state is None:
        return "post-call gates failed: state unavailable"
    log_ref = (
        str(ctx.resolved_roadblock_log_path)
        if ctx.resolved_roadblock_log_path is not None
        else None
    )
    ctx.new_state = _build_candidate_ledger(
        ctx.state,
        ctx.delta,
        step_name=ctx.step_name,
        attempts_increment=ctx.attempts,
        roadblocks=ctx.roadblocks,
        roadblock_policy=ctx.roadblock_policy,
        roadblock_log_ref=log_ref,
    )
    outcome = evaluate_post_call_catalog_gates(
        ctx.delta,
        ctx.new_state,
        harness_id=str(ctx.profile["harness_id"]),
        gates_path=ctx.gates_catalog_path,
        failures_path=ctx.failures_catalog_path,
        base_dir=ctx.base_dir,
    )
    _record_gate_outcome(ctx, outcome)
    if outcome.blocked or ctx.new_state is None:
        return outcome.reason or "ledger validation failed"

    _capture_delta_disagreements(ctx)
    ledger_errors = validate_ledger_state(ctx.new_state)
    if ledger_errors:
        return f"ledger validation failed: {ledger_errors}"
    return None


def _stage_gate_ratchet_review(ctx: _StepContext) -> str | None:
    """Validate an optional gate-ratchet review record for model-crossed gaps."""
    if ctx.ratchet_record is None:
        ctx.ratchet_outcome = {"status": "skipped", "promote": False, "errors": []}
        return None
    outcome = evaluate_gate_ratchet(ctx.ratchet_record)
    ctx.ratchet_outcome = outcome
    if outcome["status"] != "accepted":
        ctx.last_gate_id = "gate_ratchet_check"
        return f"gate_ratchet_review failed: {outcome['errors']}"
    return None


def _stage_human_approval_gate(ctx: _StepContext) -> str | None:
    """Require explicit human approval ahead of committing under catalog approval_policy."""
    if ctx.approval_callback is None:
        return "human_approval_required: explicit approval callback required ahead of commit"
    approval_payload: dict[str, Any] = {
        "harness_id": ctx.profile["harness_id"],
        "step_name": ctx.step_name,
        "delta": ctx.delta,
        "candidate_state": ctx.new_state,
        "approval_mode": ctx.approval_decision.get("mode"),
        "approver_role": ctx.approval_decision.get("approver_role"),
        "matched_triggers": list(ctx.approval_decision.get("matched_triggers", [])),
    }
    if not bool(ctx.approval_callback(approval_payload)):
        return "human_approval_required: approval declined"
    return None


def _stage_commit_state(ctx: _StepContext) -> str | None:
    """Persist validated Ledger state atomically via temporary file replacement."""
    if ctx.new_state is None:
        return "commit failed: candidate state unavailable"
    ctx.target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = ctx.target_path.with_suffix(f"{ctx.target_path.suffix}.tmp")
    tmp_path.write_text(json.dumps(ctx.new_state, indent=2), encoding="utf-8")
    tmp_path.replace(ctx.target_path)
    ctx.committed = True
    return None


def _stage_emit_telemetry(ctx: _StepContext) -> str | None:
    """Emit a compact schema-valid RL trajectory telemetry event."""
    _finalize_usage_snapshot(ctx, succeeded=True)
    status = "committed" if ctx.committed else "reviewed"
    reward = compute_step_reward(
        ctx.profile,
        status,
        gate_penalties=ctx.gate_penalties,
        failure_penalties=ctx.failure_penalties,
        resilience_penalties=ctx.resilience_penalties,
    )
    phase_after = (
        str(ctx.new_state["phase"])
        if isinstance(ctx.new_state, Mapping) and isinstance(ctx.new_state.get("phase"), str)
        else None
    )
    _emit_step_trajectory(ctx, status=status, reward_signal=reward, phase_after=phase_after)
    return None


STAGE_HANDLERS: dict[str, Callable[[_StepContext], str | None]] = {
    "load_state": _stage_load_state,
    "project_context": _stage_project_context,
    "pre_call_gates": _stage_pre_call_gates,
    "invoke_handler": _stage_invoke_handler,
    "adversarial_review": _stage_adversarial_review,
    "post_call_gates": _stage_post_call_gates,
    "gate_ratchet_review": _stage_gate_ratchet_review,
    "human_approval_gate": _stage_human_approval_gate,
    "commit_state": _stage_commit_state,
    "emit_telemetry": _stage_emit_telemetry,
}
