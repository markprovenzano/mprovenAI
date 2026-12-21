"""Single-microstep orchestration across the adaptive stage sequence."""

from collections.abc import (
    Mapping,
    Sequence,
)
from pathlib import Path
from typing import Any

from mprovenAI.harness.loop.context import (
    HARNESSES_CATALOG_PATH,
    LEDGER_PATH,
    AdversarialCallback,
    ApprovalCallback,
    RoadblockCallback,
    SleepFn,
    StepHandler,
    TelemetryCallback,
    UsageSnapshotCallback,
    _StepContext,
)
from mprovenAI.harness.loop.profiles import resolve_harness_profile
from mprovenAI.harness.loop.responses import (
    _build_blocked_step_response,
    _build_success_step_response,
)
from mprovenAI.harness.loop.retries import (
    _execute_stage_sequence,
    _load_step_catalog_policies,
    _resolve_companion_log_path,
)
from mprovenAI.harness.loop.sequence import _resolve_step_topology_and_sequence
from mprovenAI.harness.loop.usage import _clone_initial_usage_snapshot
from mprovenAI.harness.routing import (
    MODELS_CATALOG_PATH,
    ROUTERS_CATALOG_PATH,
)
from mprovenAI.harness.runtime_policy import (
    FAILURES_CATALOG_PATH,
    GATES_CATALOG_PATH,
    INPUT_FORMATS_CATALOG_PATH,
    LOOP_TOPOLOGIES_CATALOG_PATH,
    RESILIENCE_CATALOG_PATH,
    evaluate_approval_policy,
)
from mprovenAI.projection.project import SkillLoader


def run_step(  # noqa: PLR0913, PLR0917
    state: dict[str, Any] | None = None,
    step_name: str = "init",
    ledger_path: Path | None = None,
    skill_names: Sequence[str] | None = None,
    skill_loader: SkillLoader | None = None,
    handler: StepHandler | None = None,
    harness_id: str | None = None,
    harnesses_catalog_path: Path = HARNESSES_CATALOG_PATH,
    approval_callback: ApprovalCallback | None = None,
    goal: Mapping[str, Any] | None = None,
    adversarial_reviewer: AdversarialCallback | None = None,
    telemetry_callback: TelemetryCallback | None = None,
    ratchet_record: Mapping[str, Any] | None = None,
    gates_catalog_path: Path = GATES_CATALOG_PATH,
    failures_catalog_path: Path = FAILURES_CATALOG_PATH,
    resilience_catalog_path: Path = RESILIENCE_CATALOG_PATH,
    resilience_policy_id: str | None = None,
    roadblock_callback: RoadblockCallback | None = None,
    base_dir: Path = Path("."),
    episode_id: str | None = None,
    step_index: int | None = None,
    input_formats_catalog_path: Path = INPUT_FORMATS_CATALOG_PATH,
    input_format_id: str | None = None,
    models_catalog_path: Path = MODELS_CATALOG_PATH,
    routers_catalog_path: Path = ROUTERS_CATALOG_PATH,
    router_id: str | None = None,
    shadow_router_id: str | None = None,
    usage_snapshot: Mapping[str, Any] | None = None,
    roadblock_persistence_mode: str | None = None,
    roadblock_log_path: Path | None = None,
    allow_planned_models: bool = False,
    require_model_slot: bool = False,
    sleep_fn: SleepFn | None = None,
    pacing_mode: str | None = None,
    usage_update_mode: str | None = None,
    usage_snapshot_callback: UsageSnapshotCallback | None = None,
    loop_topologies_catalog_path: Path = LOOP_TOPOLOGIES_CATALOG_PATH,
    loop_topology_id: str | None = None,
) -> dict[str, Any]:
    """Execute one microstep through the adaptive stage sequence loaded from catalogs."""
    profile, profile_error = resolve_harness_profile(
        harness_id,
        catalog_path=harnesses_catalog_path,
    )
    if profile_error is not None or profile is None:
        return {
            "status": "blocked",
            "reason": f"harness profile failed: {profile_error}",
        }

    active_topology, sequence, seq_error = _resolve_step_topology_and_sequence(
        profile,
        goal=goal,
        loop_topologies_catalog_path=loop_topologies_catalog_path,
        loop_topology_id=loop_topology_id,
    )
    if seq_error is not None:
        return {
            "status": "blocked",
            "reason": seq_error,
            "harness_id": profile["harness_id"],
        }

    loaded, policy_error = _load_step_catalog_policies(
        profile,
        goal=goal,
        resilience_catalog_path=resilience_catalog_path,
        resilience_policy_id=resilience_policy_id,
        input_formats_catalog_path=input_formats_catalog_path,
        input_format_id=input_format_id,
        roadblock_persistence_mode=roadblock_persistence_mode,
        roadblock_log_path=roadblock_log_path,
        pacing_mode=pacing_mode,
        usage_update_mode=usage_update_mode,
    )
    if policy_error is not None or loaded is None:
        return {
            "status": "blocked",
            "reason": policy_error or "step policy load failed",
            "harness_id": profile["harness_id"],
        }

    target_path = ledger_path or LEDGER_PATH
    rb_policy = loaded["roadblock_policy"]
    ctx = _StepContext(
        target_path=target_path,
        step_name=step_name,
        profile=profile,
        state=state,
        skill_names=skill_names,
        skill_loader=skill_loader,
        handler=handler,
        approval_callback=approval_callback,
        goal=goal,
        adversarial_reviewer=adversarial_reviewer,
        telemetry_callback=telemetry_callback,
        roadblock_callback=roadblock_callback,
        ratchet_record=ratchet_record,
        gates_catalog_path=gates_catalog_path,
        failures_catalog_path=failures_catalog_path,
        resilience_catalog_path=resilience_catalog_path,
        input_formats_catalog_path=input_formats_catalog_path,
        models_catalog_path=models_catalog_path,
        routers_catalog_path=routers_catalog_path,
        resilience_policy_id=resilience_policy_id,
        input_format_id=input_format_id,
        router_id=router_id,
        shadow_router_id=shadow_router_id,
        usage_snapshot=usage_snapshot,
        allow_planned_models=allow_planned_models,
        require_model_slot=require_model_slot,
        sleep_fn=sleep_fn,
        pacing_mode=pacing_mode,
        usage_update_mode=usage_update_mode,
        usage_snapshot_callback=usage_snapshot_callback,
        base_dir=base_dir,
        episode_id=episode_id,
        step_index=step_index,
        input_formats=loaded["input_formats"],
        active_input_format=loaded["active_input_format"],
        active_loop_topology=active_topology,
        roadblock_policy=rb_policy,
        resolved_roadblock_log_path=_resolve_companion_log_path(
            target_path, rb_policy, roadblock_log_path
        ),
        telemetry_redact_pii=bool(loaded.get("telemetry_redact_pii", True)),
        working_usage_snapshot=_clone_initial_usage_snapshot(usage_snapshot),
        active_pacing_mode=str(loaded["active_pacing_mode"]),
        active_usage_update_policy=dict(loaded["active_usage_update_policy"]),
        approval_decision=evaluate_approval_policy(profile, goal),
    )
    stage_error = _execute_stage_sequence(ctx, sequence, loaded["resilience_policies"])
    if stage_error is not None:
        return _build_blocked_step_response(ctx, stage_error)
    return _build_success_step_response(ctx)
