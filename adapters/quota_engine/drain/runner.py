"""Independent per-lane continuous offline drain loop executor."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta
from typing import Any

from adapters.quota_engine.clock_resets import parse_iso_utc
from adapters.quota_engine.drain.funnel import (
    DrainWaveState,
    finalize_drain_metrics,
    load_real_work_suite_ids,
)
from adapters.quota_engine.drain.helpers import (
    group_items_by_lane,
    order_local_lanes_warm_first,
    resolve_drain_worker_count,
)
from adapters.quota_engine.drain.modes import (
    DEFAULT_DRAIN_TRACE_LOG,
    DrainJobRunner,
    build_default_drain_job_runner,
    project_drain_warehouse,
    select_eligible_drain_models,
)
from adapters.quota_engine.drain.outcomes import DrainOutcome
from adapters.quota_engine.drain.pacing import load_bootstrap_sample_floor
from adapters.quota_engine.drain.preflight import is_checker_only_drain_result
from adapters.quota_engine.drain.scheduler import _Sched, _WaveCtx
from adapters.quota_engine.engine import UnifiedQuotaEngine


def _update_wave_streak(  # noqa: PLR0913
    streaks: dict[str, int],
    key: str,
    res: Mapping[str, Any],
    *,
    max_err: int,
    checker_only: bool,
    checker_streaks: dict[str, int] | None = None,
) -> DrainOutcome:
    if checker_only:
        if bool(res.get("drafter_succeeded", True)):
            streaks[key] = 0
        if checker_streaks is not None:
            checker_streaks[key] = checker_streaks.get(key, 0) + 1
        return DrainOutcome.CHECKER_SKIPPED
    if checker_streaks is not None:
        checker_streaks[key] = 0
    if bool(res.get("succeeded", True)):
        streaks[key] = 0
        return DrainOutcome.DONE
    streaks[key] = streaks.get(key, 0) + 1
    return DrainOutcome.HALTED if streaks[key] >= max_err else DrainOutcome.FAILED


def run_drain_wave_item(  # noqa: PLR0913
    engine: UnifiedQuotaEngine,
    item: Mapping[str, Any],
    session: Mapping[str, Any],
    *,
    current: datetime,
    post_reset: bool,
    job_runner: DrainJobRunner | None,
    streaks: dict[str, int],
    max_err: int,
    lock: threading.Lock | None = None,
    checker_streaks: dict[str, int] | None = None,
) -> tuple[DrainOutcome, float, Mapping[str, Any]]:
    """Execute one planned drain wave item honoring reset guards, admission, and error caps."""
    key, guard = f"{item['provider']}:{item['upstream_model']}", lock or threading.Lock()
    with guard:
        if streaks.get(key, 0) >= max_err or (
            checker_streaks is not None and checker_streaks.get(key, 0) >= max_err
        ):
            return DrainOutcome.SKIP, 0.0, {}
    rdt = parse_iso_utc(item.get("reset_at_utc"))
    if not post_reset and rdt is not None and current >= rdt:
        return DrainOutcome.POST_RESET_SKIP, 0.0, {}
    dec = engine.check_admission(
        item["provider"],
        item["upstream_model"],
        stakes="drain",
        active_drain_session=session,
        now=current,
    )
    if not dec.admitted or job_runner is None:
        return DrainOutcome.SKIP, 0.0, {}
    res = job_runner(item)
    checker_only = is_checker_only_drain_result(res)
    ok = bool(res.get("succeeded", True))
    if not bool(res.get("already_recorded")) and not checker_only:
        engine.record_call_result(
            item["provider"],
            item["upstream_model"],
            status_code=int(res.get("status_code") or (200 if ok else 503)),
            headers=res.get("headers"),
            error_body=str(res.get("error_body") or "") if not ok else None,
            total_tokens=int(res.get("total_tokens") or 0),
            completion_tokens=int(res.get("completion_tokens") or 0),
            succeeded=ok,
            now=current,
        )
    cost = float(res.get("cost_usd") or 0.0)
    with guard:
        status = _update_wave_streak(
            streaks,
            key,
            res,
            max_err=max_err,
            checker_only=checker_only,
            checker_streaks=checker_streaks,
        )
    return status, cost, res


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
