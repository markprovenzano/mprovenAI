"""Uniform blocked and passing microstep response assembly."""

from collections.abc import Mapping
from typing import Any

from mprovenAI.harness.loop.context import _StepContext
from mprovenAI.harness.loop.records import _emit_step_trajectory
from mprovenAI.harness.loop.sequence import compute_step_reward
from mprovenAI.harness.loop.usage import _finalize_usage_snapshot
from mprovenAI.harness.runtime_policy import build_plain_english_guidance


def _attach_catalog_response_metadata(
    payload: dict[str, Any],
    ctx: _StepContext,
) -> dict[str, Any]:
    """Attach optional warnings, routing, pacing, usage, token, and roadblock metadata."""
    if ctx.backoff_schedule_ms:
        payload["backoff_schedule_ms"] = list(ctx.backoff_schedule_ms)
    if ctx.gate_warnings:
        payload["gate_warnings"] = list(ctx.gate_warnings)
    if ctx.routing_decision is not None:
        payload["routing_decision"] = dict(ctx.routing_decision)
    if isinstance(ctx.active_input_format, Mapping):
        payload["input_format_id"] = ctx.active_input_format.get("format_id")
    if isinstance(ctx.active_loop_topology, Mapping):
        payload["loop_topology_id"] = ctx.active_loop_topology.get("topology_id")
    if ctx.attempted_models and "attempted_models" not in payload:
        payload["attempted_models"] = list(ctx.attempted_models)
    payload["roadblock_persistence_mode"] = str(ctx.roadblock_policy.get("mode", "ledger_embedded"))
    payload["pacing_mode"] = ctx.active_pacing_mode
    payload["sleep_applied_ms"] = ctx.sleep_applied_ms
    usage_mode = str(ctx.active_usage_update_policy.get("mode", "none"))
    payload["usage_update_mode"] = usage_mode
    payload["usage_updates_applied"] = ctx.usage_updates_applied
    payload["token_usage"] = {
        "input_tokens": ctx.input_tokens,
        "output_tokens": ctx.output_tokens,
        "total_tokens": ctx.input_tokens + ctx.output_tokens,
    }
    if usage_mode == "propagate_to_caller" and ctx.working_usage_snapshot is not None:
        payload["updated_usage_snapshot"] = dict(ctx.working_usage_snapshot)
    return payload


def _build_blocked_step_response(ctx: _StepContext, stage_error: str) -> dict[str, Any]:
    """Build a uniform blocked step result and emit its schema-valid RL trajectory record."""
    _finalize_usage_snapshot(ctx, succeeded=False)
    reward = compute_step_reward(
        ctx.profile,
        "blocked",
        stage_error,
        gate_penalties=ctx.gate_penalties,
        failure_penalties=ctx.failure_penalties,
        resilience_penalties=ctx.resilience_penalties,
    )
    _emit_step_trajectory(ctx, status="blocked", reward_signal=reward, phase_after=None)
    blocked: dict[str, Any] = {
        "status": "blocked",
        "reason": stage_error,
        "harness_id": ctx.profile["harness_id"],
        "stages_executed": list(ctx.executed_stages),
        "reward_signal": reward,
        "attempts": ctx.attempts,
        "failure_ids": list(dict.fromkeys(ctx.failure_ids)),
        "telemetry_events": list(ctx.telemetry_events),
    }
    if ctx.delta is not None:
        blocked["delta"] = ctx.delta
    if ctx.roadblocks:
        blocked["roadblock_record"] = ctx.roadblocks[-1]
        blocked["roadblocks"] = list(ctx.roadblocks)
    if ctx.circuit_breaker_tripped:
        blocked["circuit_breaker_tripped"] = True
    if ctx.active_resilience_policy_id is not None:
        blocked["resilience_policy_id"] = ctx.active_resilience_policy_id
    if ctx.attempted_models:
        blocked["attempted_models"] = list(ctx.attempted_models)
    blocked["user_guidance"] = build_plain_english_guidance(
        stage_error=stage_error,
        failure_ids=ctx.failure_ids,
        circuit_breaker_tripped=ctx.circuit_breaker_tripped,
        explicit_guidance=ctx.user_guidance,
        routing_decision=ctx.routing_decision,
    )
    return _attach_catalog_response_metadata(blocked, ctx)


def _build_success_step_response(ctx: _StepContext) -> dict[str, Any]:
    """Build a uniform passing step result and ensure RL trajectory emission."""
    _finalize_usage_snapshot(ctx, succeeded=True)
    final_status = "committed" if ctx.committed else "reviewed"
    reward = compute_step_reward(
        ctx.profile,
        final_status,
        gate_penalties=ctx.gate_penalties,
        failure_penalties=ctx.failure_penalties,
        resilience_penalties=ctx.resilience_penalties,
    )
    if not ctx.telemetry_events:
        phase_after = (
            str(ctx.new_state["phase"])
            if isinstance(ctx.new_state, Mapping) and isinstance(ctx.new_state.get("phase"), str)
            else None
        )
        _emit_step_trajectory(
            ctx, status=final_status, reward_signal=reward, phase_after=phase_after
        )
    result: dict[str, Any] = {
        "status": final_status,
        "state": ctx.new_state,
        "delta": ctx.delta,
        "path": str(ctx.target_path),
        "skills": list(ctx.active_skills),
        "harness_id": ctx.profile["harness_id"],
        "stages_executed": list(ctx.executed_stages),
        "reward_signal": reward,
        "attempts": ctx.attempts,
        "telemetry_events": list(ctx.telemetry_events),
    }
    if ctx.adversarial_outcome is not None:
        result["adversarial_outcome"] = ctx.adversarial_outcome
    if ctx.ratchet_outcome is not None:
        result["ratchet_outcome"] = ctx.ratchet_outcome
    if ctx.roadblocks:
        result["roadblocks"] = list(ctx.roadblocks)
    return _attach_catalog_response_metadata(result, ctx)
