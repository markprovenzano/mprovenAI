"""Bounded resilience retries, stage execution, and step policy loading."""

from collections.abc import (
    Mapping,
    Sequence,
)
from pathlib import Path
from typing import Any

from mprovenAI.harness.loop.context import (
    STAGE_TO_ROADBLOCK_SOURCE,
    _StepContext,
)
from mprovenAI.harness.loop.pre_call import (
    _default_skill_loader,
    _evaluate_step_routing,
)
from mprovenAI.harness.loop.records import _capture_roadblock
from mprovenAI.harness.loop.seams import render_projected_prompt
from mprovenAI.harness.loop.stages import STAGE_HANDLERS
from mprovenAI.harness.loop.usage import (
    _apply_pending_usage_updates,
    _sync_policy_modes,
)
from mprovenAI.harness.runtime_policy import (
    TELEMETRY_CATALOG_PATH,
    apply_retry_pacing,
    compute_backoff_ms,
    load_input_formats_catalog,
    load_resilience_catalog,
    load_telemetry_catalog,
    redact_sensitive_text,
    resolve_input_format,
    resolve_pacing_mode,
    resolve_resilience_policy,
    resolve_roadblock_persistence_policy,
    resolve_telemetry_redact_pii,
    resolve_usage_update_policy,
    should_retry_failure,
)
from mprovenAI.projection.project import (
    SkillLoader,
    project_ledger_slice,
)


def _prepare_retry_context(
    ctx: _StepContext,
    policy: Mapping[str, Any],
    stage_error: str,
    retry_attempt: int,
) -> None:
    """Prepare bounded retry context, pacing, usage updates, and retry slice for next attempt."""
    ctx.attempts = retry_attempt + 1
    _sync_policy_modes(ctx, policy)
    delay_ms = compute_backoff_ms(policy, retry_attempt)
    ctx.backoff_schedule_ms.append(delay_ms)
    ctx.sleep_applied_ms += apply_retry_pacing(
        delay_ms,
        pacing_mode=ctx.active_pacing_mode,
        sleep_fn=ctx.sleep_fn,
    )
    _apply_pending_usage_updates(ctx)
    if (
        str(ctx.active_usage_update_policy.get("mode", "none")) != "none"
        and ctx.working_usage_snapshot is not None
    ):
        _evaluate_step_routing(ctx)

    if policy.get("inject_error_trace", True) is True:
        ctx.retry_context = {
            "attempt": ctx.attempts,
            "previous_error": stage_error,
            "failure_ids": list(dict.fromkeys(ctx.failure_ids)),
            "input_format_id": policy.get("retry_input_format_id"),
            "retry_policy_id": ctx.active_resilience_policy_id,
        }
    else:
        ctx.retry_context = None

    retry_format, _err = resolve_input_format(
        ctx.input_formats,
        explicit_format_id=ctx.input_format_id,
        profile=ctx.profile,
        goal=ctx.goal,
        retry_policy=policy,
        is_retry=True,
    )
    should_reproject = ctx.state is not None and (
        policy.get("expand_context_on_retry") is True
        or (isinstance(retry_format, Mapping) and bool(retry_format.get("include_retry_context")))
    )
    if should_reproject and ctx.state is not None:
        ctx.active_input_format = retry_format
        loader: SkillLoader = (
            _default_skill_loader if ctx.skill_loader is None else ctx.skill_loader
        )
        ctx.projected = project_ledger_slice(
            ctx.state,
            ctx.step_name,
            skill_names=ctx.active_skills,
            skill_loader=loader,
            input_format=retry_format,
            retry_context=ctx.retry_context,
            redactor=redact_sensitive_text,
        )
        ctx.context = render_projected_prompt(ctx.projected)

    ctx.last_gate_id = None
    ctx.last_failure_id = None
    ctx.last_retryable = False
    ctx.last_failure_policy_id = None


def _handle_stage_failure(
    ctx: _StepContext,
    stage_name: str,
    stage_error: str,
    resilience_policies: Mapping[str, Mapping[str, Any]],
    retry_tracker: dict[str, int],
) -> bool:
    """Capture roadblock, apply resilience policy, and return True when retrying."""
    policy = resolve_resilience_policy(
        ctx.profile,
        resilience_policies,
        explicit_policy_id=ctx.resilience_policy_id,
        failure_policy_id=ctx.last_failure_policy_id,
    )
    ctx.active_resilience_policy_id = str(policy.get("policy_id", "deterministic_gate_block"))
    _sync_policy_modes(ctx, policy)
    source = STAGE_TO_ROADBLOCK_SOURCE.get(stage_name, "post_call_gate")
    _capture_roadblock(
        ctx,
        source=source,
        stage=stage_name,
        summary=stage_error,
        gate_id=ctx.last_gate_id,
        failure_id=ctx.last_failure_id,
    )
    can_retry = should_retry_failure(
        policy,
        stage_name=stage_name,
        failure_ids=ctx.failure_ids,
        gate_id=ctx.last_gate_id,
        retryable=ctx.last_retryable,
    )
    if not can_retry:
        return False

    retry_tracker["consecutive_failures"] += 1
    threshold = max(1, int(policy.get("circuit_breaker_threshold", 1)))
    max_retries = max(0, int(policy.get("max_retries", 0)))
    raw_penalty = policy.get("rl_reward_penalty")
    if isinstance(raw_penalty, int | float) and not isinstance(raw_penalty, bool):
        ctx.resilience_penalties.append(min(0.0, float(raw_penalty)))

    if retry_tracker["consecutive_failures"] >= threshold:
        ctx.circuit_breaker_tripped = True
        if policy.get("emit_roadblock_on_trip", True) is True:
            _capture_roadblock(
                ctx,
                source="resilience_escalation",
                stage="resilience_circuit_breaker",
                summary=(
                    f"Circuit breaker tripped on {ctx.active_resilience_policy_id} "
                    f"after {retry_tracker['consecutive_failures']} consecutive failures: "
                    f"{stage_error}"
                ),
                gate_id=ctx.last_gate_id,
                failure_id=ctx.last_failure_id,
            )
        return False

    if retry_tracker["retries_used"] < max_retries:
        retry_tracker["retries_used"] += 1
        _prepare_retry_context(ctx, policy, stage_error, retry_tracker["retries_used"])
        return True
    return False


def _execute_stage_sequence(
    ctx: _StepContext,
    sequence: Sequence[str],
    resilience_policies: Mapping[str, Mapping[str, Any]],
) -> str | None:
    """Execute ``sequence`` with bounded resilience retries returning final error or None."""
    retry_tracker = {"retries_used": 0, "consecutive_failures": 0}
    retry_start = sequence.index("invoke_handler") if "invoke_handler" in sequence else 0
    idx = 0
    while idx < len(sequence):
        stage_name = sequence[idx]
        stage_error = STAGE_HANDLERS[stage_name](ctx)
        ctx.executed_stages.append(stage_name)
        if stage_error is None:
            idx += 1
            continue
        if _handle_stage_failure(ctx, stage_name, stage_error, resilience_policies, retry_tracker):
            idx = retry_start
            continue
        return stage_error
    return None


def _resolve_companion_log_path(
    target_path: Path,
    roadblock_policy: Mapping[str, Any],
    explicit_log_path: Path | None,
) -> Path:
    """Resolve companion JSONL roadblock log path relative to the Ledger directory."""
    if explicit_log_path is not None:
        return explicit_log_path
    raw = str(roadblock_policy.get("companion_log_path") or "roadblocks.jsonl")
    candidate = Path(raw)
    return candidate if candidate.is_absolute() else (target_path.parent / candidate)


def _load_resilience_and_modes(  # noqa: PLR0913
    profile: Mapping[str, Any],
    *,
    goal: Mapping[str, Any] | None,
    resilience_catalog_path: Path,
    resilience_policy_id: str | None,
    pacing_mode: str | None,
    usage_update_mode: str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Load resilience catalog and resolve pacing and usage-update policy modes fail-closed."""
    resilience_policies, res_errors = load_resilience_catalog(resilience_catalog_path)
    if res_errors:
        return None, f"resilience catalog failed: {'; '.join(res_errors)}"

    base_policy = resolve_resilience_policy(
        profile,
        resilience_policies,
        explicit_policy_id=resilience_policy_id,
    )
    active_pacing, pacing_err = resolve_pacing_mode(
        base_policy,
        goal=goal,
        explicit_mode=pacing_mode,
    )
    if pacing_err is not None or active_pacing is None:
        return None, f"pacing_mode selection failed: {pacing_err}"

    active_usage_policy, usage_err = resolve_usage_update_policy(
        base_policy,
        goal=goal,
        explicit_mode=usage_update_mode,
    )
    if usage_err is not None or active_usage_policy is None:
        return None, f"usage_update_mode selection failed: {usage_err}"

    return {
        "resilience_policies": resilience_policies,
        "active_pacing_mode": active_pacing,
        "active_usage_update_policy": active_usage_policy,
    }, None


def _load_step_catalog_policies(  # noqa: PLR0913
    profile: Mapping[str, Any],
    *,
    goal: Mapping[str, Any] | None,
    resilience_catalog_path: Path,
    resilience_policy_id: str | None,
    input_formats_catalog_path: Path,
    input_format_id: str | None,
    roadblock_persistence_mode: str | None,
    roadblock_log_path: Path | None,
    pacing_mode: str | None,
    usage_update_mode: str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Load resilience, pacing, usage-update, input_formats, and roadblock policies fail-closed."""
    res_bundle, res_err = _load_resilience_and_modes(
        profile,
        goal=goal,
        resilience_catalog_path=resilience_catalog_path,
        resilience_policy_id=resilience_policy_id,
        pacing_mode=pacing_mode,
        usage_update_mode=usage_update_mode,
    )
    if res_err is not None or res_bundle is None:
        return None, res_err

    input_formats, fmt_errors = load_input_formats_catalog(input_formats_catalog_path)
    if fmt_errors:
        return None, f"input_formats catalog failed: {'; '.join(fmt_errors)}"

    active_format, fmt_sel_error = resolve_input_format(
        input_formats,
        explicit_format_id=input_format_id,
        profile=profile,
        goal=goal,
    )
    if fmt_sel_error is not None:
        return None, f"input_format selection failed: {fmt_sel_error}"

    rb_policy, rb_error = resolve_roadblock_persistence_policy(
        profile,
        goal=goal,
        explicit_mode=roadblock_persistence_mode,
        explicit_log_path=roadblock_log_path,
    )
    if rb_error is not None or rb_policy is None:
        return None, f"roadblock persistence policy failed: {rb_error}"

    telemetry_catalog, _tel_errors = load_telemetry_catalog(TELEMETRY_CATALOG_PATH)
    return {
        **res_bundle,
        "input_formats": input_formats,
        "active_input_format": active_format,
        "roadblock_policy": rb_policy,
        "telemetry_redact_pii": resolve_telemetry_redact_pii(profile, telemetry_catalog),
    }, None
