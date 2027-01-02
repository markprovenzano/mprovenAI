"""Concurrent cloud and serialized local eval-sweep job execution."""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from typing import Any

from adapters.budget import CycleBudgetTracker
from adapters.eval_parts.benchmarks import benchmarks as _benchmarks
from adapters.eval_parts.canaries.canary_runner import (
    accepts_kwarg,
    build_job_budget_tracker,
    flush_canary_trajectories,
    init_sweep_tracker,
    invoke_sweep_job_call,
    job_uses_local_slot,
    rollup_job_budget,
)
from adapters.eval_parts.execution.admission_gate import (
    build_sweep_role_overrides,
    evaluate_job_admission,
    record_completed_trajectory,
    record_job_admission_outcome,
    resolve_sweep_admission_controller,
)
from adapters.eval_parts.execution.job_guards import (
    CHECKER_INFRA_REPEAT_LIMIT,
    CheckerHealth,
    SlotFaultShortCircuit,
    append_sweep_halt_trace,
    build_timeout_metric,
    invoke_with_job_timeout,
    resolve_job_timeout_seconds,
)
from adapters.eval_parts.execution.pool_constraints import apply_constrained_discovery_pool_caps
from adapters.eval_parts.execution.slow_lane import (
    SlowLaneGate,
    clamp_role_timeout_override,
    collect_observed_slot_latencies,
    cooperative_stop_reached,
    effective_admitted_timeout,
    remaining_deadline_seconds,
)
from adapters.eval_parts.faults.infra_faults import (
    build_checker_unavailable_metric,
    find_catalog_slot_entry,
)
from adapters.eval_parts.scheduling.dimension_ranking import prepare_sweep_job, replacement_checker
from adapters.eval_parts.scheduling.local_schedule import (
    group_local_jobs_by_model,
    resolve_live_local_load_state,
)
from adapters.eval_parts.scoring.metrics import extract_run_metric, variant_step_name
from adapters.eval_parts.scoring.version_provenance import attach_run_version_provenance
from adapters.quota_parts.admission import TelemetryAdmissionController


def _invoke_with_optional_lease(  # noqa: PLR0913
    active: Mapping[str, Any],
    slot_id: str,
    checker_id: str,
    ctx: Mapping[str, Any],
    *,
    d_ovr: Mapping[str, Any] | None,
    c_ovr: Mapping[str, Any] | None,
    job_tracker: CycleBudgetTracker | None,
    local_lock: threading.Lock,
    timeout_seconds: float | None,
    admission: TelemetryAdmissionController,
    decision: Any,
) -> tuple[dict[str, Any] | None, bool, int]:
    step_name = str(active["case"]["step_name"])
    eff_step = variant_step_name(step_name) if active.get("upstream_model_override") else step_name
    accepts = accepts_kwarg(ctx["gate_loop_runner"], "budget_tracker")
    uses_local = job_uses_local_slot(active, slot_id, checker_id, ctx)
    eff_d = clamp_role_timeout_override(d_ovr, timeout_seconds, allow_raise=True)
    eff_c = clamp_role_timeout_override(c_ovr, timeout_seconds)
    call = lambda: invoke_sweep_job_call(  # noqa: E731
        active,
        slot_id=slot_id,
        checker_id=checker_id,
        d_ovr=eff_d,
        c_ovr=eff_c,
        eff_step=eff_step,
        ctx=ctx,
        job_tracker=job_tracker,
        local_lock=None,
        accepts_tracker=accepts,
    )
    slot_entry = find_catalog_slot_entry(ctx.get("models_catalog"), slot_id)
    with ExitStack() as stack:
        if slot_entry is not None:
            stack.enter_context(admission.lease(slot_entry, decision=decision))
        if uses_local:
            stack.enter_context(local_lock)
        return invoke_with_job_timeout(call, timeout_seconds=timeout_seconds)


def _pre_dispatch_halt(
    job: Mapping[str, Any],
    tracker: CycleBudgetTracker | None,
    short_circuit: SlotFaultShortCircuit,
    ctx: Mapping[str, Any],
) -> bool:
    if cooperative_stop_reached(ctx):
        return True
    if short_circuit.is_tripped(job):
        short_circuit.note_skipped(job)
        return True
    if tracker is not None and not tracker.check_before_call().allowed:
        tracker.note_skipped_item()
        return True
    return False


def _execute_job_inner(  # noqa: PLR0913
    job: Mapping[str, Any],
    *,
    ctx: Mapping[str, Any],
    health: CheckerHealth,
    short_circuit: SlotFaultShortCircuit,
    admission: TelemetryAdmissionController,
    local_lock: threading.Lock,
    log_lock: threading.Lock,
    pending_canaries: list[tuple[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any]]],
) -> dict[str, Any] | None:
    tracker: CycleBudgetTracker | None = ctx.get("budget_tracker")
    if _pre_dispatch_halt(job, tracker, short_circuit, ctx):
        return None
    active, slot_id, checker_id = prepare_sweep_job(job, health.excluded(), ctx)
    is_direct_canary = active["case"].get("kind") == "reviewer_canary" and not ctx.get(
        "custom_gate_loop_runner"
    )
    if not checker_id and not is_direct_canary:
        return build_checker_unavailable_metric(active)
    raw_var = str(active.get("upstream_model_override") or "").strip()
    is_explore = bool(raw_var and (slot_id, raw_var) in (ctx.get("explore_variant_pairs") or set()))
    active["is_exploration_variant"] = is_explore
    d_ovr, c_ovr = build_sweep_role_overrides(active, slot_id, checker_id, ctx)
    resolve_live_local_load_state(active, slot_id, d_ovr, ctx)
    timeout_s = resolve_job_timeout_seconds(
        ctx,
        tracker,
        slot_id=slot_id,
        is_cold_load=bool(active.get("local_cold_load")),
        role_overrides=d_ovr,
    )
    decision, skip_metric = evaluate_job_admission(
        active, slot_id, d_ovr, ctx, controller=admission, base_timeout_seconds=timeout_s
    )
    if skip_metric is not None:
        skip_metric = _benchmarks.attach_benchmark_grade(skip_metric, active, {})
        rollup_job_budget(tracker, None, skip_metric)
        return skip_metric
    timeout_s = effective_admitted_timeout(timeout_s, decision, tracker, ctx)
    if (rem_dl := remaining_deadline_seconds(ctx)) is not None:
        timeout_s = min(timeout_s, rem_dl) if timeout_s is not None else rem_dl
    if timeout_s is not None and timeout_s <= 0.0:
        if tracker is not None:
            tracker.check_before_call()
            tracker.note_skipped_item()
        return None
    job_tracker = build_job_budget_tracker(tracker)
    report, timed_out, elapsed_ms = _invoke_with_optional_lease(
        active,
        slot_id,
        checker_id,
        ctx,
        d_ovr=d_ovr,
        c_ovr=c_ovr,
        job_tracker=job_tracker,
        local_lock=local_lock,
        timeout_seconds=timeout_s,
        admission=admission,
        decision=decision,
    )
    if timed_out or report is None:
        metric = build_timeout_metric(active, elapsed_ms)
        record_job_admission_outcome(active, slot_id, d_ovr, ctx, metric, controller=admission)
        rollup_job_budget(tracker, job_tracker, metric)
        short_circuit.maybe_trip_from_metric(active, metric)
        return metric
    metric = _benchmarks.attach_benchmark_grade(
        {
            **extract_run_metric(active, report, local_slots=ctx.get("local_slot_set")),
            "is_exploration_variant": is_explore,
        },
        active,
        report,
    )
    case = active["case"]
    attach_run_version_provenance(
        metric,
        case,
        dataset_revision=str(ctx.get("dataset_revision") or ""),
        scope=str((ctx.get("discovery") or {}).get("scope") or "all"),
        slot_upstreams=ctx.get("slot_upstream_models"),
    )
    record_completed_trajectory(
        report, case, metric, ctx=ctx, log_lock=log_lock, pending_canaries=pending_canaries
    )
    record_job_admission_outcome(active, slot_id, d_ovr, ctx, metric, controller=admission)
    rollup_job_budget(tracker, job_tracker, metric)
    short_circuit.maybe_trip_from_metric(active, metric)
    if ctx.get("rotate_checker") and metric.get("checker_infra"):
        health.note_infra(checker_id)
    return metric


def _execute_job(  # noqa: PLR0913
    job: Mapping[str, Any],
    *,
    ctx: Mapping[str, Any],
    health: CheckerHealth,
    short_circuit: SlotFaultShortCircuit,
    local_lock: threading.Lock,
    log_lock: threading.Lock,
    pending_canaries: list[tuple[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any]]],
    admission: TelemetryAdmissionController | None = None,
    slow_lane: SlowLaneGate | None = None,
) -> dict[str, Any] | None:
    ctrl = admission if admission is not None else resolve_sweep_admission_controller(ctx)
    inner_kw: dict[str, Any] = {
        "ctx": ctx,
        "health": health,
        "short_circuit": short_circuit,
        "admission": ctrl,
        "local_lock": local_lock,
        "log_lock": log_lock,
        "pending_canaries": pending_canaries,
    }
    gate = slow_lane.job_lock(job) if slow_lane is not None else None
    if gate is not None:
        with gate:
            return _execute_job_inner(job, **inner_kw)
    return _execute_job_inner(job, **inner_kw)


def _run_sequential_batch(
    batch: Sequence[Mapping[str, Any]], exec_kw: Mapping[str, Any]
) -> list[dict[str, Any]]:
    ctx = exec_kw["ctx"]
    out: list[dict[str, Any]] = []
    for job in batch:
        if cooperative_stop_reached(ctx):
            break
        if (res := _execute_job(job, **exec_kw)) is not None:
            out.append(res)
    return out


def _dispatch_partitioned_jobs(
    cloud_jobs: Sequence[Mapping[str, Any]],
    local_jobs: Sequence[Mapping[str, Any]],
    *,
    exec_kw: Mapping[str, Any],
    max_concurrency: int,
) -> list[dict[str, Any]]:
    if max_concurrency <= 1 and not local_jobs:
        return _run_sequential_batch(cloud_jobs, exec_kw)
    workers = max(1, min(max_concurrency, len(cloud_jobs) + (1 if local_jobs else 0)))
    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        cloud_futs = [pool.submit(_execute_job, j, **exec_kw) for j in cloud_jobs]
        local_fut = pool.submit(_run_sequential_batch, local_jobs, exec_kw) if local_jobs else None
        results.extend(item for f in cloud_futs if (item := f.result()) is not None)
        if local_fut is not None:
            results.extend(local_fut.result())
    return results


def run_scheduled_jobs(
    jobs: Sequence[Mapping[str, Any]], *, ctx: Mapping[str, Any], max_concurrency: int
) -> list[dict[str, Any]]:
    """Run cloud jobs concurrently and local jobs sequentially grouped by model."""
    if not jobs:
        return []
    health, short_circuit = CheckerHealth(), SlotFaultShortCircuit()
    local_lock, log_lock = threading.Lock(), threading.Lock()
    pending_canaries: list[tuple[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any]]] = []
    tracker: CycleBudgetTracker | None = ctx.get("budget_tracker")
    local_slot_set = set(ctx.get("local_slot_set") or ())
    cloud_jobs, local_jobs = group_local_jobs_by_model(
        jobs,
        local_slots=local_slot_set,
        resolved_local=ctx.get("resolved_local_models"),
        slot_upstreams=ctx.get("slot_upstream_models"),
        preloaded_models=ctx.get("loaded_local_models"),
        sample_counts=ctx.get("local_tag_sample_counts"),
    )
    constrained_pools = apply_constrained_discovery_pool_caps(jobs, ctx)
    admission = resolve_sweep_admission_controller(ctx)
    exec_kw: dict[str, Any] = {
        "ctx": ctx,
        "health": health,
        "short_circuit": short_circuit,
        "admission": admission,
        "local_lock": local_lock,
        "log_lock": log_lock,
        "pending_canaries": pending_canaries,
        "slow_lane": SlowLaneGate(
            ctx.get("models_catalog"),
            local_slot_set,
            constrained_pools,
            observed_latencies=collect_observed_slot_latencies(ctx),
            admission=admission,
            runtime_policy=ctx.get("eval_runtime_policy"),
        ),
    }
    results = _dispatch_partitioned_jobs(
        cloud_jobs, local_jobs, exec_kw=exec_kw, max_concurrency=max_concurrency
    )
    flush_canary_trajectories(pending_canaries, results, ctx=ctx, log_lock=log_lock)
    if isinstance(ctx, dict):
        ctx["short_circuited_slots"] = short_circuit.snapshot()
    if tracker is not None and tracker.halted:
        append_sweep_halt_trace(tracker, ctx, log_lock)
    return results


__all__ = [
    "CHECKER_INFRA_REPEAT_LIMIT",
    "CheckerHealth",
    "init_sweep_tracker",
    "replacement_checker",
    "run_scheduled_jobs",
]
