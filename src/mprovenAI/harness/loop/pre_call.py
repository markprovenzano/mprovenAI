"""Load, project, route, and pre-call gate stages for one microstep."""

from collections.abc import Mapping
from typing import Any

from mprovenAI.harness.loop.context import _StepContext
from mprovenAI.harness.loop.records import _record_gate_outcome
from mprovenAI.harness.loop.seams import render_projected_prompt
from mprovenAI.harness.loop.state import load_state
from mprovenAI.harness.routing import route_from_catalogs
from mprovenAI.harness.runtime_policy import (
    evaluate_pre_call_catalog_gates,
    lookup_failure_metadata,
    redact_sensitive_text,
)
from mprovenAI.harness.skills import (
    load_skill_summary,
    resolve_step_skills,
)
from mprovenAI.projection.project import (
    SkillLoader,
    estimate_token_count,
    project_ledger_slice,
)


def _default_skill_loader(skill_name: str) -> str:
    """Load and validate a disk skill summary using the default skills directory."""
    return load_skill_summary(skill_name)


def _stage_load_state(ctx: _StepContext) -> str | None:
    """Load active Ledger state from disk when the caller omitted an in-memory snapshot."""
    if ctx.state is None:
        ctx.state = load_state(ctx.target_path)
    return None


def _enforce_required_model_slot(ctx: _StepContext, decision: Mapping[str, Any]) -> str | None:
    """Fail closed with catalog failure metadata and guidance when a model slot is required."""
    require_model = ctx.require_model_slot or (
        isinstance(ctx.goal, Mapping) and ctx.goal.get("require_model_slot") is True
    )
    if not require_model or decision.get("selected_model_id") is not None:
        return None
    availability = str(decision.get("availability_status", "no_eligible_slots"))
    fid = "rate_limit_exceeded" if availability == "quota_exhausted" else "model_unavailable"
    meta = lookup_failure_metadata(fid, ctx.failures_catalog_path)
    if fid not in ctx.failure_ids:
        ctx.failure_ids.append(fid)
    if meta["rl_penalty"] is not None:
        ctx.failure_penalties.append(float(meta["rl_penalty"]))
    ctx.last_failure_id = fid
    ctx.last_retryable = False
    ctx.last_failure_policy_id = meta["resilience_policy_id"]
    raw_guidance = decision.get("user_guidance")
    if isinstance(raw_guidance, str) and raw_guidance.strip():
        ctx.user_guidance = raw_guidance.strip()
    return f"no eligible model slot available ({availability})"


def _evaluate_step_routing(ctx: _StepContext) -> str | None:
    """Evaluate catalog routing against ``ctx.working_usage_snapshot`` and update ctx."""
    allowed_statuses = ("active", "planned") if ctx.allow_planned_models else ("active",)
    shadow_statuses = (
        ("active", "planned")
        if (
            ctx.allow_planned_models
            or ctx.shadow_router_id is not None
            or ctx.working_usage_snapshot is not None
        )
        else ("active",)
    )
    decision, route_err = route_from_catalogs(
        models_catalog_path=ctx.models_catalog_path,
        routers_catalog_path=ctx.routers_catalog_path,
        router_id=ctx.router_id,
        shadow_router_id=ctx.shadow_router_id,
        goal=ctx.goal,
        usage_snapshot=ctx.working_usage_snapshot,
        harness_profile=ctx.profile,
        estimated_input_tokens=estimate_token_count(ctx.context),
        allowed_model_statuses=allowed_statuses,
        shadow_allowed_statuses=shadow_statuses,
    )
    if route_err is not None or decision is None:
        return f"routing failed: {route_err}"
    ctx.routing_decision = decision
    return None


def _stage_project_context(ctx: _StepContext) -> str | None:
    """Resolve step skills, project pure Ledger slice from input_formats, and evaluate routing."""
    if ctx.state is None:
        return "projection failed: state unavailable"
    ctx.active_skills = (
        resolve_step_skills(ctx.step_name, harness_id=str(ctx.profile["harness_id"]))
        if ctx.skill_names is None
        else tuple(ctx.skill_names)
    )
    loader: SkillLoader = _default_skill_loader if ctx.skill_loader is None else ctx.skill_loader
    try:
        ctx.projected = project_ledger_slice(
            ctx.state,
            ctx.step_name,
            skill_names=ctx.active_skills,
            skill_loader=loader,
            input_format=ctx.active_input_format,
            retry_context=ctx.retry_context,
            redactor=redact_sensitive_text,
        )
    except (FileNotFoundError, ValueError) as exc:
        return f"skill contract failed: {exc}"
    ctx.context = render_projected_prompt(ctx.projected)

    route_err = _evaluate_step_routing(ctx)
    if route_err is not None or ctx.routing_decision is None:
        return route_err or "routing failed"
    return _enforce_required_model_slot(ctx, ctx.routing_decision)


def _stage_pre_call_gates(ctx: _StepContext) -> str | None:
    """Run locked core invariants plus active pre_call catalog gates and failure safeguards."""
    if ctx.projected is None:
        return "pre-call gates failed: projected payload unavailable"
    outcome = evaluate_pre_call_catalog_gates(
        ctx.projected,
        ctx.context,
        harness_id=str(ctx.profile["harness_id"]),
        gates_path=ctx.gates_catalog_path,
        failures_path=ctx.failures_catalog_path,
        base_dir=ctx.base_dir,
    )
    _record_gate_outcome(ctx, outcome)
    return outcome.reason if outcome.blocked else None
