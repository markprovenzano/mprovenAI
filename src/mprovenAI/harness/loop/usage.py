"""Usage snapshot cloning, pacing sync, and policy-controlled updates."""

from collections.abc import Mapping
from typing import Any

from mprovenAI.harness.loop.context import _StepContext
from mprovenAI.harness.routing import apply_usage_snapshot_update
from mprovenAI.harness.runtime_policy import (
    resolve_pacing_mode,
    resolve_usage_update_policy,
)


def _clone_initial_usage_snapshot(
    usage_snapshot: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Create an isolated copy of caller ``usage_snapshot`` so caller dicts stay immutable."""
    if not isinstance(usage_snapshot, Mapping):
        return None
    raw_models = usage_snapshot.get("models")
    models_copy = (
        [dict(item) for item in raw_models if isinstance(item, Mapping)]
        if isinstance(raw_models, list)
        else []
    )
    return {**usage_snapshot, "models": models_copy}


def _sync_policy_modes(ctx: _StepContext, policy: Mapping[str, Any]) -> None:
    """Synchronize active pacing_mode and usage_update_policy from resolved resilience policy."""
    resolved_pacing, pacing_err = resolve_pacing_mode(
        policy,
        goal=ctx.goal,
        explicit_mode=ctx.pacing_mode,
    )
    if pacing_err is None and resolved_pacing is not None:
        ctx.active_pacing_mode = resolved_pacing
    resolved_usage, usage_err = resolve_usage_update_policy(
        policy,
        goal=ctx.goal,
        explicit_mode=ctx.usage_update_mode,
    )
    if usage_err is None and resolved_usage is not None:
        ctx.active_usage_update_policy = resolved_usage


def _should_mutate_usage_snapshot(ctx: _StepContext) -> bool:
    """Return True when live usage_snapshot updates are active for this step."""
    mode = str(ctx.active_usage_update_policy.get("mode", "none"))
    if mode == "none":
        return False
    explicit_goal_mode = (
        isinstance(ctx.goal, Mapping)
        and isinstance(ctx.goal.get("usage_update_mode"), str)
        and bool(str(ctx.goal.get("usage_update_mode")).strip())
    )
    return (
        ctx.working_usage_snapshot is not None
        or ctx.usage_update_mode is not None
        or explicit_goal_mode
    )


def _apply_pending_usage_updates(ctx: _StepContext) -> None:
    """Apply buffered failed-attempt slot health/cooldown updates per active usage policy."""
    if not _should_mutate_usage_snapshot(ctx):
        ctx.pending_failed_attempts.clear()
        return
    for attempt in ctx.pending_failed_attempts:
        updated, changed = apply_usage_snapshot_update(
            ctx.working_usage_snapshot,
            model_id=str(attempt["model_id"]),
            failure_id=str(attempt["failure_id"]),
            usage_update_policy=ctx.active_usage_update_policy,
            retry_after_seconds=attempt.get("retry_after_seconds"),
        )
        if changed:
            ctx.working_usage_snapshot = updated
            ctx.usage_updates_applied += 1
    ctx.pending_failed_attempts.clear()


def _finalize_usage_snapshot(ctx: _StepContext, *, succeeded: bool) -> None:
    """Finalize live usage_snapshot updates and optional caller propagation once per step."""
    if ctx.usage_finalized:
        return
    ctx.usage_finalized = True
    _apply_pending_usage_updates(ctx)
    mode = str(ctx.active_usage_update_policy.get("mode", "none"))
    if succeeded and _should_mutate_usage_snapshot(ctx):
        routing = ctx.routing_decision if isinstance(ctx.routing_decision, Mapping) else {}
        target_model = ctx.observed_model_id or routing.get("selected_model_id")
        if isinstance(target_model, str) and target_model.strip():
            updated, changed = apply_usage_snapshot_update(
                ctx.working_usage_snapshot,
                model_id=target_model.strip(),
                failure_id=None,
                usage_update_policy=ctx.active_usage_update_policy,
                input_tokens=ctx.input_tokens,
                output_tokens=ctx.output_tokens,
                cost_usd=ctx.observed_cost_usd,
            )
            if changed:
                ctx.working_usage_snapshot = updated
                ctx.usage_updates_applied += 1
    if (
        mode == "propagate_to_caller"
        and ctx.working_usage_snapshot is not None
        and ctx.usage_snapshot_callback is not None
    ):
        ctx.usage_snapshot_callback(dict(ctx.working_usage_snapshot))
