"""Independent per-lane continuous offline drain loop executor."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta
from typing import Any

from adapters.drain.execution.funnel import (
    DrainWaveState,
    finalize_drain_metrics,
    load_real_work_suite_ids,
)
from adapters.drain.execution.modes import (
    DEFAULT_DRAIN_TRACE_LOG,
    DrainJobRunner,
    build_default_drain_job_runner,
    project_drain_warehouse,
    select_eligible_drain_models,
)
from adapters.drain.execution.scheduler import _Sched, _WaveCtx, run_drain_wave_item
from adapters.drain.helpers import (
    group_items_by_lane,
    order_local_lanes_warm_first,
    resolve_drain_worker_count,
)
from adapters.drain.planning.pacing import load_bootstrap_sample_floor
from adapters.quota_engine.clock_resets import parse_iso_utc
from adapters.quota_engine.engine import UnifiedQuotaEngine


def _at_stop(ctx: _WaveCtx, state: DrainWaveState, cur: datetime) -> bool:
    return (
        (ctx.eff_stop is not None and cur >= ctx.eff_stop)
        or (ctx.max_iterations is not None and state.dispatched >= ctx.max_iterations)
        or (ctx.max_cost > 0.0 and state.spent >= ctx.max_cost)
    )


def _run_multi_wave(
    ctx: _WaveCtx,
    waves: tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]],
    state: DrainWaveState,
    now_fn: Callable[[], datetime],
    sleep_fn: Callable[[float], None],
) -> None:
    sched = _Sched(
        ctx,
        group_items_by_lane(waves[0]),
        group_items_by_lane(waves[1]),
        waves[2],
        state,
        ThreadPoolExecutor(max_workers=ctx.parallel),
    )
    try:
        while not _at_stop(ctx, state, (cur := now_fn())):
            cap = sched.capacity()
            ready, wait_s = sched.pick_ready(cur, cap) if cap > 0 else ([], None)
            if ready:
                sched.submit(ready, cur)
            if sched.in_flight:
                timeout = sched.wait_timeout(cur, wait_s)
                done, _ = wait(sched.in_flight, timeout=timeout, return_when=FIRST_COMPLETED)
                sched.harvest(done)
                continue
            if wait_s and (ctx.eff_stop is None or cur + timedelta(seconds=wait_s) < ctx.eff_stop):
                sleep_fn(wait_s)
                continue
            break
        if ctx.eff_stop is not None and cur >= ctx.eff_stop:
            ctx.stop_event.set()
        sched.drain()
    except BaseException:
        ctx.stop_event.set()
        sched.cancel_all()
        raise
    else:
        sched.pool.shutdown(wait=True)


def execute_drain_waves(  # noqa: PLR0913
    engine: UnifiedQuotaEngine,
    plan: Mapping[str, Any],
    session: Mapping[str, Any],
    *,
    job_runner: DrainJobRunner | None,
    clock: Callable[[], datetime] | None = None,
    sleeper: Callable[[float], None] | None = None,
    max_iterations: int | None = None,
    max_parallel_lanes: int | None = None,
    **post_opts: Any,
) -> dict[str, Any]:
    """Run independent per-lane drain loop preserving partial metrics and projection on Ctrl+C."""
    started_at = parse_iso_utc(plan.get("started_at_utc"))
    eff_stop = parse_iso_utc(plan.get("effective_stop_utc")) or parse_iso_utc(
        plan.get("ends_at_utc")
    )
    tag = lambda k, w: [{**i, "wave": w} for i in (plan.get(k) or []) if isinstance(i, Mapping)]  # noqa: E731
    ordered_local = order_local_lanes_warm_first(
        tag("local_lanes", "local"),
        warm_local_models=post_opts.get("warm_local_models"),
        probe_transport=post_opts.get("probe_transport"),
    )
    waves = (
        tag("expiring_first_wave", "expiring_first"),
        tag("standard_cloud_wave", "standard"),
        ordered_local,
    )
    parallel = resolve_drain_worker_count(waves[0], waves[1], waves[2], max_parallel_lanes)
    raw_boot = plan.get("bootstrap_min_samples")
    advisory_target = (
        int(raw_boot)
        if isinstance(raw_boot, int) and not isinstance(raw_boot, bool) and raw_boot > 0
        else load_bootstrap_sample_floor(post_opts.get("workspace_root"))
    )
    now_fn, sleep_fn, state = clock or engine.now, sleeper or time.sleep, DrainWaveState()
    raw_stop = post_opts.get("stop_event")
    stop_event = raw_stop if isinstance(raw_stop, threading.Event) else threading.Event()
    ctx = _WaveCtx(
        engine,
        session,
        bool(plan.get("use_post_reset_budget")),
        int(plan.get("max_consecutive_infra_errors_per_model") or 3),
        float(plan.get("max_cost_usd") or 0.0),
        eff_stop,
        job_runner,
        max_iterations,
        parallel,
        load_real_work_suite_ids(post_opts.get("workspace_root")),
        started_at,
        bool(plan.get("ignore_proportional_pacing")),
        str(plan.get("mode") or "mixed"),
        advisory_target,
        stop_event,
        now_fn,
    )
    if job_runner is None:
        return state.metrics(0)
    interrupted = False
    try:
        _run_multi_wave(ctx, waves, state, now_fn, sleep_fn)
    except KeyboardInterrupt:
        interrupted = True
    return finalize_drain_metrics(
        plan, state, interrupted=interrupted, opts=post_opts, projector_fn=project_drain_warehouse
    )


__all__ = [
    "DEFAULT_DRAIN_TRACE_LOG",
    "DrainJobRunner",
    "build_default_drain_job_runner",
    "execute_drain_waves",
    "project_drain_warehouse",
    "run_drain_wave_item",
    "select_eligible_drain_models",
]
