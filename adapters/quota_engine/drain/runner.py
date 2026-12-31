"""Multi-wave concurrent offline drain loop executor."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from adapters.quota_engine.clock_resets import parse_iso_utc
from adapters.quota_engine.drain.funnel import (
    DrainWaveState as _WaveState,
)
from adapters.quota_engine.drain.funnel import (
    finalize_drain_metrics,
    load_real_work_suite_ids,
)
from adapters.quota_engine.drain.modes import (
    DEFAULT_DRAIN_TRACE_LOG,
    DrainJobRunner,
    build_default_drain_job_runner,
    project_drain_warehouse,
    select_eligible_drain_models,
)
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_parts.trickle import resolve_default_max_concurrency


@dataclass(frozen=True)
class _WaveCtx:
    engine: UnifiedQuotaEngine
    session: Mapping[str, Any]
    post_reset: bool
    max_err: int
    max_cost: float
    eff_stop: datetime | None
    job_runner: DrainJobRunner | None
    max_iterations: int | None
    parallel: int
    real_work_suites: tuple[str, ...] = ()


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
) -> tuple[str, float, Mapping[str, Any]]:
    """Execute one planned drain wave item honoring reset guards, admission, and error caps."""
    key = f"{item['provider']}:{item['upstream_model']}"
    if streaks.get(key, 0) >= max_err:
        return "skip", 0.0, {}
    rdt = parse_iso_utc(item.get("reset_at_utc"))
    if not post_reset and rdt is not None and current >= rdt:
        return "post_reset_skip", 0.0, {}
    dec = engine.check_admission(
        item["provider"],
        item["upstream_model"],
        stakes="drain",
        active_drain_session=session,
        now=current,
    )
    if not dec.admitted or job_runner is None:
        return "skip", 0.0, {}
    res = job_runner(item)
    ok = bool(res.get("succeeded", True))
    if not bool(res.get("already_recorded")):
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
    with lock or threading.Lock():
        if ok:
            streaks[key] = 0
            return "done", float(res.get("cost_usd") or 0.0), res
        streaks[key] = streaks.get(key, 0) + 1
        return ("halted" if streaks[key] >= max_err else "failed"), 0.0, res


def _is_reset_blocked(
    ctx: _WaveCtx, item: Mapping[str, Any], key: str, state: _WaveState, cur: datetime
) -> bool:
    rdt = parse_iso_utc(item.get("reset_at_utc"))
    if not rdt or cur < rdt:
        return False
    state.resets.add(f"{key}@{item['reset_at_utc']}")
    if ctx.post_reset:
        return False
    if key not in state.post_reset_seen:
        state.post_reset_seen.add(key)
        state.skipped += 1
    return True


def _min_opt(a: float | None, b: float | None) -> float | None:
    if a is None:
        return b
    return a if b is None else min(a, b)


def _pick_lane_item(
    ctx: _WaveCtx,
    lane: str,
    group: Sequence[Mapping[str, Any]],
    state: _WaveState,
    cur: datetime,
) -> tuple[Mapping[str, Any] | None, float | None]:
    n = len(group)
    start = state.lane_cursors.get(lane, 0) % n
    min_wait: float | None = None
    for offset in range(n):
        idx = (start + offset) % n
        item = group[idx]
        key = f"{item['provider']}:{item['upstream_model']}"
        if state.streaks.get(key, 0) >= ctx.max_err:
            continue
        prepared = state.funnel.prepare_item(item, key, ctx.real_work_suites)
        if prepared is None or _is_reset_blocked(ctx, prepared, key, state, cur):
            continue
        dec = ctx.engine.check_admission(
            prepared["provider"],
            prepared["upstream_model"],
            stakes="drain",
            active_drain_session=ctx.session,
            now=cur,
        )
        if dec.admitted:
            state.lane_cursors[lane] = (idx + 1) % n
            return prepared, min_wait
        if not dec.tier_unavailable and dec.retry_after_seconds > 0:
            min_wait = _min_opt(min_wait, dec.retry_after_seconds)
    return None, min_wait


def _select_cloud(
    ctx: _WaveCtx, items: Sequence[Mapping[str, Any]], state: _WaveState, cur: datetime
) -> tuple[list[Mapping[str, Any]], float | None]:
    by_lane: dict[str, list[Mapping[str, Any]]] = {}
    for item in items:
        key = f"{item['provider']}:{item['upstream_model']}"
        by_lane.setdefault(str(item.get("lane_key") or key), []).append(item)
    batch: list[Mapping[str, Any]] = []
    min_wait: float | None = None
    for lane, group in by_lane.items():
        picked, wait_s = _pick_lane_item(ctx, lane, group, state, cur)
        if picked is not None:
            batch.append(picked)
        min_wait = _min_opt(min_wait, wait_s)
    return batch, min_wait


def _pick_batch(
    ctx: _WaveCtx,
    waves: tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]],
    state: _WaveState,
    cur: datetime,
) -> tuple[list[Mapping[str, Any]], float | None]:
    exp, std, loc = waves
    batch, wait_s = _select_cloud(ctx, exp, state, cur)
    if not batch:
        batch, w2 = _select_cloud(ctx, std, state, cur)
        wait_s = _min_opt(wait_s, w2)
    if loc and (batch or state.prev_local_ts != cur or ctx.max_iterations is not None):
        cand = loc[state.loc_idx % len(loc)]
        if state.streaks.get(f"{cand['provider']}:{cand['upstream_model']}", 0) < ctx.max_err:
            batch.append(cand)
            state.loc_idx += 1
            state.prev_local_ts = cur
    return batch, wait_s


def _dispatch_parallel(
    ctx: _WaveCtx,
    batch: Sequence[Mapping[str, Any]],
    state: _WaveState,
    one_fn: Callable[[Mapping[str, Any]], tuple[Mapping[str, Any], str, float, Mapping[str, Any]]],
    rw_n: int,
) -> None:
    pool = ThreadPoolExecutor(max_workers=min(ctx.parallel, len(batch)))
    try:
        for fut in as_completed([pool.submit(one_fn, it) for it in batch]):
            item, out, cost, res = fut.result()
            state.dispatched += 1
            state.note(item, out, cost, res, rw_suite_count=rw_n)
    except KeyboardInterrupt:
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    else:
        pool.shutdown(wait=True)


def _dispatch_and_note(
    ctx: _WaveCtx, batch: Sequence[Mapping[str, Any]], state: _WaveState, cur: datetime
) -> None:
    lock, rw_n = threading.Lock(), len(ctx.real_work_suites)

    def _one(it: Mapping[str, Any]) -> tuple[Mapping[str, Any], str, float, Mapping[str, Any]]:
        out, cost, res = run_drain_wave_item(
            ctx.engine,
            it,
            ctx.session,
            current=cur,
            post_reset=ctx.post_reset,
            job_runner=ctx.job_runner,
            streaks=state.streaks,
            max_err=ctx.max_err,
            lock=lock,
        )
        return it, out, cost, res

    if ctx.parallel > 1 and len(batch) > 1:
        _dispatch_parallel(ctx, batch, state, _one, rw_n)
        return
    for it in batch:
        item, out, cost, res = _one(it)
        state.dispatched += 1
        state.note(item, out, cost, res, rw_suite_count=rw_n)


def _at_stop(ctx: _WaveCtx, state: _WaveState, cur: datetime) -> bool:
    return (
        (ctx.eff_stop is not None and cur >= ctx.eff_stop)
        or (ctx.max_iterations is not None and state.dispatched >= ctx.max_iterations)
        or (ctx.max_cost > 0.0 and state.spent >= ctx.max_cost)
    )


def _run_multi_wave(
    ctx: _WaveCtx,
    waves: tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]],
    state: _WaveState,
    now_fn: Callable[[], datetime],
    sleep_fn: Callable[[float], None],
) -> None:
    while not _at_stop(ctx, state, (cur := now_fn())):
        batch, wait_s = _pick_batch(ctx, waves, state, cur)
        if not batch:
            if wait_s and (ctx.eff_stop is None or cur + timedelta(seconds=wait_s) < ctx.eff_stop):
                sleep_fn(wait_s)
                continue
            break
        if ctx.max_iterations is not None and state.dispatched + len(batch) > ctx.max_iterations:
            batch = batch[: max(0, ctx.max_iterations - state.dispatched)]
        state.waves += 1
        state.conc_batches += int(ctx.parallel > 1 and len(batch) > 1)
        _dispatch_and_note(ctx, batch, state, cur)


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
    """Run multi-wave drain loop preserving partial metrics and warehouse projection on Ctrl+C."""
    eff_stop = parse_iso_utc(plan.get("effective_stop_utc")) or parse_iso_utc(
        plan.get("ends_at_utc")
    )
    ctx = _WaveCtx(
        engine,
        session,
        bool(plan.get("use_post_reset_budget")),
        int(plan.get("max_consecutive_infra_errors_per_model") or 3),
        float(plan.get("max_cost_usd") or 0.0),
        eff_stop,
        job_runner,
        max_iterations,
        max(1, int(max_parallel_lanes or resolve_default_max_concurrency())),
        load_real_work_suite_ids(post_opts.get("workspace_root")),
    )
    now_fn, sleep_fn, state = clock or engine.now, sleeper or time.sleep, _WaveState()
    tag = lambda k, w: [{**i, "wave": w} for i in (plan.get(k) or []) if isinstance(i, Mapping)]  # noqa: E731
    waves = (
        tag("expiring_first_wave", "expiring_first"),
        tag("standard_cloud_wave", "standard"),
        tag("local_lanes", "local"),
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
