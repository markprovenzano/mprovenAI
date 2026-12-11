"""Gate outcome recording, roadblock capture, and trajectory emission."""

import time
from collections.abc import Mapping
from typing import Any

from mprovenAI.harness.loop.context import _StepContext
from mprovenAI.harness.runtime_policy import (
    GateEvaluationResult,
    append_roadblock_to_jsonl,
    build_roadblock_record,
    build_trajectory_record,
    verify_telemetry_redaction,
)


def _record_gate_outcome(ctx: _StepContext, outcome: GateEvaluationResult) -> None:
    """Record gate warnings, RL penalty weights, failure links, and retry metadata on ctx."""
    ctx.gate_warnings.extend(outcome.warnings)
    ctx.gate_penalties.extend(outcome.gate_penalties)
    ctx.failure_penalties.extend(outcome.failure_penalties)
    for fid in outcome.failure_ids:
        if fid not in ctx.failure_ids:
            ctx.failure_ids.append(fid)
    ctx.last_gate_id = outcome.gate_id
    ctx.last_failure_id = outcome.failure_ids[0] if outcome.failure_ids else None
    ctx.last_retryable = outcome.retryable
    ctx.last_failure_policy_id = outcome.resilience_policy_id


def _capture_roadblock(  # noqa: PLR0913
    ctx: _StepContext,
    *,
    source: str,
    stage: str,
    summary: str,
    gate_id: str | None = None,
    failure_id: str | None = None,
) -> dict[str, Any]:
    """Create, deduplicate, persist per catalog mode, and emit a schema-valid roadblock_record."""
    probe = build_roadblock_record(
        source=source,
        harness_id=str(ctx.profile["harness_id"]),
        step_name=ctx.step_name,
        stage=stage,
        summary=summary,
        gate_id=gate_id,
        failure_id=failure_id,
        attempt_count=ctx.attempts,
        attempted_models=ctx.attempted_models,
        pacing_mode=ctx.active_pacing_mode,
        usage_update_mode=str(ctx.active_usage_update_policy.get("mode", "none")),
        total_tokens=ctx.input_tokens + ctx.output_tokens,
    )
    rb_id = str(probe["roadblock_id"])
    next_count = ctx.roadblock_counts.get(rb_id, 0) + 1
    ctx.roadblock_counts[rb_id] = next_count
    record = {**probe, "occurrence_count": next_count}
    ctx.roadblocks = [item for item in ctx.roadblocks if item.get("roadblock_id") != rb_id]
    ctx.roadblocks.append(record)
    mode = str(ctx.roadblock_policy.get("mode", "ledger_embedded"))
    if (
        mode in {"companion_jsonl", "dual_ledger_and_jsonl"}
        and ctx.resolved_roadblock_log_path is not None
    ):
        append_roadblock_to_jsonl(ctx.resolved_roadblock_log_path, record)
    if ctx.roadblock_callback is not None:
        ctx.roadblock_callback(record)
    return record


def _emit_step_trajectory(
    ctx: _StepContext,
    *,
    status: str,
    reward_signal: float,
    phase_after: str | None,
) -> dict[str, Any]:
    """Build and emit a schema-valid rl_trajectory_record for passing or blocked steps."""
    phase_before = (
        str(ctx.state["phase"])
        if isinstance(ctx.state, Mapping) and isinstance(ctx.state.get("phase"), str)
        else None
    )
    elapsed_ms = max(0, int((time.monotonic() - ctx.started_monotonic) * 1000))
    routing = ctx.routing_decision if isinstance(ctx.routing_decision, Mapping) else {}
    input_fmt_id = (
        str(ctx.active_input_format["format_id"])
        if isinstance(ctx.active_input_format, Mapping)
        and isinstance(ctx.active_input_format.get("format_id"), str)
        else None
    )
    loop_topo_id = (
        str(ctx.active_loop_topology["topology_id"])
        if isinstance(ctx.active_loop_topology, Mapping)
        and isinstance(ctx.active_loop_topology.get("topology_id"), str)
        else None
    )
    effective_cost = (
        ctx.observed_cost_usd
        if ctx.observed_cost_usd > 0
        else float(routing.get("estimated_cost_usd", 0.0))
    )
    selected_model = ctx.observed_model_id or routing.get("selected_model_id")
    selected_tier = ctx.observed_delegation_tier or routing.get("selected_delegation_tier")
    event = build_trajectory_record(
        profile=ctx.profile,
        step_name=ctx.step_name,
        phase_before=phase_before,
        phase_after=phase_after,
        status=status,
        reward_signal=reward_signal,
        goal=ctx.goal,
        stages_executed=ctx.executed_stages,
        failure_ids=ctx.failure_ids,
        latency_ms=elapsed_ms,
        episode_id=ctx.episode_id,
        step_index=ctx.step_index,
        router_id=routing.get("router_id"),
        selected_model_id=selected_model,
        selected_delegation_tier=selected_tier,
        propensity_score=routing.get("propensity_score"),
        estimated_cost_usd=effective_cost,
        input_format_id=input_fmt_id,
        loop_topology_id=loop_topo_id,
        roadblock_persistence_mode=str(ctx.roadblock_policy.get("mode", "ledger_embedded")),
        shadow_evaluation=routing.get("shadow_evaluation"),
        redact_pii=ctx.telemetry_redact_pii,
        input_tokens=ctx.input_tokens,
        output_tokens=ctx.output_tokens,
        attempt_count=ctx.attempts,
        attempted_models=ctx.attempted_models,
        pacing_mode=ctx.active_pacing_mode,
        sleep_applied_ms=ctx.sleep_applied_ms,
        usage_update_mode=str(ctx.active_usage_update_policy.get("mode", "none")),
        usage_updates_applied=ctx.usage_updates_applied,
    )
    redaction_hits = verify_telemetry_redaction(event, check_pii=ctx.telemetry_redact_pii)
    if redaction_hits:
        ctx.gate_warnings.append(f"telemetry redaction guard blocked export: {redaction_hits}")
        return event
    ctx.telemetry_events.append(event)
    if ctx.telemetry_callback is not None:
        ctx.telemetry_callback(event)
    return event
