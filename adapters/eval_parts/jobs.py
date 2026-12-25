"""Execute one scheduled eval job per drafter slot and skip repeated checker faults."""

from __future__ import annotations

import inspect
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

from adapters.budget import CycleBudgetConfig, CycleBudgetTracker, resolve_cycle_budget
from adapters.model_check_parts.loop_fallback import _apply_secret_backend_override
from adapters.model_check_parts.telemetry_log import append_trajectory_jsonl

from . import benchmarks as _benchmarks
from .canary_runner import (
    PER_JOB_HALT_CONDITIONS,
    build_job_budget_tracker,
    flush_canary_trajectories,
    invoke_sweep_job_call,
    job_uses_local_slot,
    rollup_job_budget,
)
from .exploration import clamped_explore_max_tokens
from .infra_faults import check_job_pool_cooldown
from .job_guards import (
    SlotFaultShortCircuit,
    append_sweep_halt_trace,
    build_timeout_metric,
    enrich_trajectory_for_case,
    invoke_with_job_timeout,
    resolve_job_timeout_seconds,
)
from .local_schedule import group_local_jobs_by_model
from .metrics import extract_run_metric, variant_step_name
from .pool_constraints import apply_constrained_discovery_pool_caps
from .slow_lane import (
    CHECKER_INFRA_REPEAT_LIMIT,  # noqa: F401
    CheckerHealth,
    SlowLaneGate,
    clamp_role_timeout_override,
    record_slot_timeout_cooldown,
    replacement_checker,
)
from .version_provenance import attach_run_version_provenance


def _prepared_job(job: Mapping[str, Any], health: CheckerHealth, ctx: Mapping[str, Any]) -> dict:
    updated = dict(job)
    if not ctx.get("rotate_checker"):
        return updated
    updated["checker_slot_id"] = replacement_checker(
        updated, health.excluded(), ctx.get("discovery") or {}
    )
    return updated


def _accepts_kwarg(func: Callable[..., Any], name: str) -> bool:
    try:
        params = inspect.signature(func).parameters.values()
    except (TypeError, ValueError):
        return False
    kinds = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    return any(
        p.kind == inspect.Parameter.VAR_KEYWORD or (p.name == name and p.kind in kinds)
        for p in params
    )


def _build_role_overrides(
    active: Mapping[str, Any], slot_id: str, checker_id: str, ctx: Mapping[str, Any]
) -> tuple[Mapping[str, Any] | None, Mapping[str, Any] | None]:
    ovr_args = (ctx["models_catalog"], ctx["preferred_secret_backend"], ctx["backends"])
    local_models = ctx.get("resolved_local_models") or {}
    local_endpoints = ctx.get("resolved_local_endpoints") or {}
    upstream_ovr = active.get("upstream_model_override") or local_models.get(slot_id)
    base_d: dict[str, Any] = {
        k: str(v)
        for k, v in (
            ("upstream_model", upstream_ovr),
            ("endpoint_url", local_endpoints.get(slot_id)),
        )
        if v
    }
    explore_pairs = ctx.get("explore_variant_pairs") or set()
    raw_variant = str(active.get("upstream_model_override") or "").strip()
    if raw_variant and (slot_id, raw_variant) in explore_pairs:
        base_d["max_output_tokens"] = clamped_explore_max_tokens(slot_id, ctx["models_catalog"])
    base_c = {
        k: str(v)
        for k, v in (
            ("upstream_model", local_models.get(checker_id)),
            ("endpoint_url", local_endpoints.get(checker_id)),
        )
        if v
    }
    return (
        _apply_secret_backend_override(slot_id, base_d or None, *ovr_args),
        _apply_secret_backend_override(checker_id, base_c or None, *ovr_args),
    )


def _invoke_job_report(  # noqa: PLR0913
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
) -> tuple[dict[str, Any] | None, bool, int]:
    step_name = str(active["case"]["step_name"])
    eff_step = variant_step_name(step_name) if active.get("upstream_model_override") else step_name
    accepts = _accepts_kwarg(ctx["gate_loop_runner"], "budget_tracker")
    uses_local = job_uses_local_slot(active, slot_id, checker_id, ctx)
    cold_local = uses_local and bool(active.get("local_cold_load"))
    eff_d = clamp_role_timeout_override(d_ovr, timeout_seconds, allow_raise=cold_local)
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
    if uses_local:
        with local_lock:
            return invoke_with_job_timeout(call, timeout_seconds=timeout_seconds)
    return invoke_with_job_timeout(call, timeout_seconds=timeout_seconds)


def _execute_job_inner(  # noqa: PLR0913
    job: Mapping[str, Any],
    *,
    ctx: Mapping[str, Any],
    health: CheckerHealth,
    short_circuit: SlotFaultShortCircuit,
    local_lock: threading.Lock,
    log_lock: threading.Lock,
    pending_canaries: list[tuple[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any]]],
) -> dict[str, Any] | None:
    tracker: CycleBudgetTracker | None = ctx.get("budget_tracker")
    if short_circuit.is_tripped(job):
        short_circuit.note_skipped(job)
        return None
    if tracker is not None and not tracker.check_before_call().allowed:
        tracker.note_skipped_item()
        return None
    active = _prepared_job(job, health, ctx)
    slot_id, checker_id = str(active["slot_id"]), str(active["checker_slot_id"])
    explore_pairs = ctx.get("explore_variant_pairs") or set()
    raw_variant = str(active.get("upstream_model_override") or "").strip()
    is_explore = bool(raw_variant and (slot_id, raw_variant) in explore_pairs)
    active["is_exploration_variant"] = is_explore
    d_ovr, c_ovr = _build_role_overrides(active, slot_id, checker_id, ctx)
    if (cooling_metric := check_job_pool_cooldown(active, slot_id, d_ovr, ctx)) is not None:
        cooling_metric = _benchmarks.attach_benchmark_grade(cooling_metric, active, {})
        rollup_job_budget(tracker, None, cooling_metric)
        return cooling_metric
    timeout_s = resolve_job_timeout_seconds(
        ctx,
        tracker,
        slot_id=slot_id,
        is_cold_load=bool(active.get("local_cold_load")),
        role_overrides=d_ovr,
    )
    if timeout_s is not None and timeout_s <= 0.0:
        if tracker is not None:
            tracker.check_before_call()
            tracker.note_skipped_item()
        return None
    job_tracker = build_job_budget_tracker(tracker)
    report, timed_out, elapsed_ms = _invoke_job_report(
        active,
        slot_id,
        checker_id,
        ctx,
        d_ovr=d_ovr,
        c_ovr=c_ovr,
        job_tracker=job_tracker,
        local_lock=local_lock,
        timeout_seconds=timeout_s,
    )
    if timed_out or report is None:
        metric = build_timeout_metric(active, elapsed_ms)
        record_slot_timeout_cooldown(slot_id, d_ovr, ctx)
        rollup_job_budget(tracker, job_tracker, metric)
        short_circuit.maybe_trip_from_metric(active, metric)
        return metric
    metric = extract_run_metric(active, report)
    metric["is_exploration_variant"] = is_explore
    metric = _benchmarks.attach_benchmark_grade(metric, active, report)
    case = active["case"]
    attach_run_version_provenance(
        metric,
        case,
        dataset_revision=str(ctx.get("dataset_revision") or ""),
        scope=str((ctx.get("discovery") or {}).get("scope") or "all"),
        slot_upstreams=ctx.get("slot_upstream_models"),
    )
    traj = report.get("rl_trajectory_record")
    if ctx["trajectory_log_path"] is not None and isinstance(traj, Mapping):
        if case.get("kind") == "reviewer_canary":
            with log_lock:
                pending_canaries.append((traj, case, metric))
        else:
            enriched_traj = enrich_trajectory_for_case(
                traj, case, metric, panel_provider_diversity=ctx.get("panel_provider_diversity")
            )
            with log_lock:
                append_trajectory_jsonl(
                    ctx["trajectory_log_path"], enriched_traj, catalogs_dir=ctx.get("catalogs_dir")
                )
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
    slow_lane: SlowLaneGate | None = None,
) -> dict[str, Any] | None:
    gate = slow_lane.job_lock(job) if slow_lane is not None else None
    if gate is not None:
        with gate:
            return _execute_job_inner(
                job,
                ctx=ctx,
                health=health,
                short_circuit=short_circuit,
                local_lock=local_lock,
                log_lock=log_lock,
                pending_canaries=pending_canaries,
            )
    return _execute_job_inner(
        job,
        ctx=ctx,
        health=health,
        short_circuit=short_circuit,
        local_lock=local_lock,
        log_lock=log_lock,
        pending_canaries=pending_canaries,
    )


def _dispatch_partitioned_jobs(
    cloud_jobs: Sequence[Mapping[str, Any]],
    local_jobs: Sequence[Mapping[str, Any]],
    *,
    exec_kw: Mapping[str, Any],
    max_concurrency: int,
) -> list[dict[str, Any]]:
    def _run_local_batch() -> list[dict[str, Any]]:
        return [res for j in local_jobs if (res := _execute_job(j, **exec_kw)) is not None]

    workers = max(1, min(max_concurrency, len(cloud_jobs) + (1 if local_jobs else 0)))
    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        cloud_futs = [pool.submit(_execute_job, j, **exec_kw) for j in cloud_jobs]
        local_fut = pool.submit(_run_local_batch) if local_jobs else None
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
    )
    constrained_pools = apply_constrained_discovery_pool_caps(jobs, ctx)
    exec_kw: dict[str, Any] = {
        "ctx": ctx,
        "health": health,
        "short_circuit": short_circuit,
        "local_lock": local_lock,
        "log_lock": log_lock,
        "pending_canaries": pending_canaries,
        "slow_lane": SlowLaneGate(ctx.get("models_catalog"), local_slot_set, constrained_pools),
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


def init_sweep_tracker(
    harness_id: str,
    budget_tracker: CycleBudgetTracker | None,
    budget_config: CycleBudgetConfig | Mapping[str, Any] | None,
) -> CycleBudgetTracker:
    """Return ``budget_tracker`` or initialize a sweep tracker with isolated per-job caps."""
    if budget_tracker is not None:
        return budget_tracker
    resolved = resolve_cycle_budget(
        harness_id=harness_id,
        budget_config=budget_config,
        apply_default_iteration_cap=False,
    )
    isolated_conditions = tuple(
        cond for cond in resolved.halt_conditions if cond not in PER_JOB_HALT_CONDITIONS
    )
    return CycleBudgetTracker(replace(resolved, halt_conditions=isolated_conditions))


__all__ = [
    "CHECKER_INFRA_REPEAT_LIMIT",
    "CheckerHealth",
    "init_sweep_tracker",
    "replacement_checker",
    "run_scheduled_jobs",
]
