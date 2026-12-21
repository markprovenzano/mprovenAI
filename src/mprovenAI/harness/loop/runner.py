"""Bounded multi-step loop orchestration over catalog-driven microsteps."""

import time
from collections.abc import (
    Mapping,
    Sequence,
)
from pathlib import Path
from typing import Any

from mprovenAI.harness.loop.context import (
    HARNESSES_CATALOG_PATH,
    AdversarialCallback,
    ApprovalCallback,
    RoadblockCallback,
    SleepFn,
    StepHandler,
    TelemetryCallback,
    UsageSnapshotCallback,
)
from mprovenAI.harness.loop.profiles import resolve_harness_profile
from mprovenAI.harness.loop.sequence import (
    _resolve_step_topology_and_sequence,
    resolve_effective_max_iterations,
)
from mprovenAI.harness.loop.step import run_step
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
)
from mprovenAI.projection.project import SkillLoader


def _evaluate_loop_outcome(
    step_result: Mapping[str, Any],
    stop_conditions: Sequence[str],
    repeated_phase_count: int,
    loop_threshold: int,
) -> tuple[str, str] | None:
    """Evaluate profile halt conditions after a completed microstep."""
    status = str(step_result.get("status", ""))
    reason = str(step_result.get("reason", ""))
    state = step_result.get("state")
    phase = state.get("phase") if isinstance(state, Mapping) else None

    outcome: tuple[str, str] | None = None
    if status == "blocked":
        if step_result.get("circuit_breaker_tripped") is True:
            outcome = ("blocked", "circuit_breaker_tripped")
        elif reason.startswith("human_approval_required") and (
            "human_approval_required" in stop_conditions
        ):
            outcome = ("blocked", "human_approval_required")
        elif "deterministic_gate_blocked" in stop_conditions:
            outcome = ("blocked", "deterministic_gate_blocked")
        else:
            outcome = ("blocked", "step_blocked")
    elif status == "reviewed" and "review_checks_complete" in stop_conditions:
        outcome = ("completed", "review_checks_complete")
    elif phase == "COMPLETE" and "ledger_phase_complete" in stop_conditions:
        outcome = ("completed", "ledger_phase_complete")
    elif repeated_phase_count >= loop_threshold:
        outcome = ("halted", "loop_detected")

    return outcome


def _resolve_next_step(current_step: str, step_result: Mapping[str, Any]) -> str:
    """Follow validated ``delta['next_step']`` transitions when present."""
    if step_result.get("status") not in {"committed", "reviewed"}:
        return current_step
    delta = step_result.get("delta")
    if isinstance(delta, Mapping):
        next_step = delta.get("next_step")
        if isinstance(next_step, str) and next_step.strip():
            return next_step.strip()
    return current_step


def _build_loop_response(  # noqa: PLR0913
    *,
    status: str,
    stop_reason: str,
    harness_id: str,
    iterations: int,
    sequence: Sequence[str],
    last_result: Mapping[str, Any],
    trajectory: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """Assemble a uniform bounded-loop response including RL-ready trajectory metadata."""
    response: dict[str, Any] = {
        "status": status,
        "stop_reason": stop_reason,
        "harness_id": harness_id,
        "iterations": iterations,
        "execution_sequence": list(sequence),
        "last_result": dict(last_result),
        "state": last_result.get("state"),
        "trajectory": list(trajectory),
    }
    if isinstance(last_result.get("updated_usage_snapshot"), Mapping):
        response["updated_usage_snapshot"] = dict(last_result["updated_usage_snapshot"])
    if isinstance(last_result.get("loop_topology_id"), str):
        response["loop_topology_id"] = last_result["loop_topology_id"]
    return response


def run_loop(  # noqa: PLR0913, PLR0917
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
    """Execute a bounded, goal-adaptive microstep loop governed by JSON catalogs."""
    profile, profile_error = resolve_harness_profile(
        harness_id,
        catalog_path=harnesses_catalog_path,
    )
    if profile_error is not None or profile is None:
        return {
            "status": "blocked",
            "stop_reason": "invalid_harness_catalog",
            "reason": f"harness profile failed: {profile_error}",
            "iterations": 0,
            "trajectory": [],
        }

    _active_topology, sequence, seq_error = _resolve_step_topology_and_sequence(
        profile,
        goal=goal,
        loop_topologies_catalog_path=loop_topologies_catalog_path,
        loop_topology_id=loop_topology_id,
    )
    if seq_error is not None:
        return {
            "status": "blocked",
            "stop_reason": "invalid_execution_sequence",
            "reason": seq_error,
            "harness_id": profile["harness_id"],
            "iterations": 0,
            "trajectory": [],
        }

    max_iterations = resolve_effective_max_iterations(profile, goal=goal)
    loop_threshold = int(profile["loop_detection_threshold"])
    max_wall_clock = int(profile["max_wall_clock_seconds"])
    stop_conditions = tuple(profile["stop_conditions"])
    started = time.monotonic()
    episode_id = f"ep-{profile['harness_id']}-{int(started * 1000)}"

    last_result: dict[str, Any] = {}
    trajectory: list[dict[str, Any]] = []
    last_phase: str | None = None
    repeated_phase_count = 0
    iterations = 0
    current_step = step_name
    current_usage_snapshot: Mapping[str, Any] | None = usage_snapshot

    for _ in range(max_iterations):
        if time.monotonic() - started >= max_wall_clock:
            return _build_loop_response(
                status="halted",
                stop_reason="max_wall_clock_exceeded",
                harness_id=profile["harness_id"],
                iterations=iterations,
                sequence=sequence,
                last_result=last_result,
                trajectory=trajectory,
            )

        iterations += 1
        executed_step = current_step
        last_result = run_step(
            step_name=executed_step,
            ledger_path=ledger_path,
            skill_names=skill_names,
            skill_loader=skill_loader,
            handler=handler,
            harness_id=profile["harness_id"],
            harnesses_catalog_path=harnesses_catalog_path,
            approval_callback=approval_callback,
            goal=goal,
            adversarial_reviewer=adversarial_reviewer,
            telemetry_callback=telemetry_callback,
            ratchet_record=ratchet_record,
            gates_catalog_path=gates_catalog_path,
            failures_catalog_path=failures_catalog_path,
            resilience_catalog_path=resilience_catalog_path,
            resilience_policy_id=resilience_policy_id,
            roadblock_callback=roadblock_callback,
            base_dir=base_dir,
            episode_id=episode_id,
            step_index=iterations,
            input_formats_catalog_path=input_formats_catalog_path,
            input_format_id=input_format_id,
            models_catalog_path=models_catalog_path,
            routers_catalog_path=routers_catalog_path,
            router_id=router_id,
            shadow_router_id=shadow_router_id,
            usage_snapshot=current_usage_snapshot,
            roadblock_persistence_mode=roadblock_persistence_mode,
            roadblock_log_path=roadblock_log_path,
            allow_planned_models=allow_planned_models,
            require_model_slot=require_model_slot,
            sleep_fn=sleep_fn,
            pacing_mode=pacing_mode,
            usage_update_mode=usage_update_mode,
            usage_snapshot_callback=usage_snapshot_callback,
            loop_topologies_catalog_path=loop_topologies_catalog_path,
            loop_topology_id=loop_topology_id,
        )
        if isinstance(last_result.get("updated_usage_snapshot"), Mapping):
            current_usage_snapshot = last_result["updated_usage_snapshot"]
        state = last_result.get("state")
        current_phase = (
            str(state["phase"]) if isinstance(state, Mapping) and "phase" in state else None
        )
        trajectory.append(
            {
                "iteration": iterations,
                "step_name": executed_step,
                "phase_after": current_phase,
                "status": last_result.get("status"),
                "stages_executed": list(last_result.get("stages_executed", [])),
                "reward_signal": last_result.get("reward_signal", 0.0),
            }
        )
        current_step = _resolve_next_step(executed_step, last_result)
        if current_phase is not None and current_phase == last_phase:
            repeated_phase_count += 1
        else:
            last_phase = current_phase
            repeated_phase_count = 1 if current_phase is not None else 0

        outcome = _evaluate_loop_outcome(
            last_result,
            stop_conditions,
            repeated_phase_count,
            loop_threshold,
        )
        if outcome is not None:
            loop_status, stop_reason = outcome
            return _build_loop_response(
                status=loop_status,
                stop_reason=stop_reason,
                harness_id=profile["harness_id"],
                iterations=iterations,
                sequence=sequence,
                last_result=last_result,
                trajectory=trajectory,
            )

    return _build_loop_response(
        status="halted",
        stop_reason="max_iterations_reached",
        harness_id=profile["harness_id"],
        iterations=iterations,
        sequence=sequence,
        last_result=last_result,
        trajectory=trajectory,
    )
