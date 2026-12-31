"""Independent per-lane continuous offline drain loop executor."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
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
    is_drain_reset_blocked,
    min_optional_float,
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

_FutureResult = tuple[Mapping[str, Any], str, float, Mapping[str, Any]]
_PickedItem = tuple[str, str, Mapping[str, Any]]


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


@dataclass
class _Sched:
    ctx: _WaveCtx
    exp_lanes: dict[str, list[Mapping[str, Any]]]
    std_lanes: dict[str, list[Mapping[str, Any]]]
    loc: list[dict[str, Any]]
    state: DrainWaveState
    pool: ThreadPoolExecutor
    lock: threading.Lock = field(default_factory=threading.Lock)
    in_flight: dict[Future[_FutureResult], tuple[str, str]] = field(default_factory=dict)

    def _streak(self, key: str) -> int:
        with self.lock:
            return self.state.streaks.get(key, 0)

    def _record(self, outcome: _FutureResult) -> None:
        item, out, cost, res = outcome
        self.state.dispatched += 1
        self.state.note(item, out, cost, res, rw_suite_count=len(self.ctx.real_work_suites))

    def capacity(self) -> int:
        n = len(self.in_flight)
        free = max(0, self.ctx.parallel - n)
        if self.ctx.max_iterations is None:
            return free
        return min(free, max(0, self.ctx.max_iterations - (self.state.dispatched + n)))

    def wait_timeout(self, cur: datetime, wait_s: float | None) -> float | None:
        stop = self.ctx.eff_stop
        timeout = max(0.0, (stop - cur).total_seconds()) if stop is not None else None
        if wait_s is not None and wait_s > 0.0 and len(self.in_flight) < self.ctx.parallel:
            timeout = min_optional_float(timeout, wait_s)
        return timeout

    def _pick_lane(
        self, lane: str, group: Sequence[Mapping[str, Any]], cur: datetime
    ) -> tuple[Mapping[str, Any] | None, float | None]:
        n, st, min_wait = len(group), self.state, None
        start = st.lane_cursors.get(lane, 0) % n
        for offset in range(n):
            idx = (start + offset) % n
            item = group[idx]
            key = f"{item['provider']}:{item['upstream_model']}"
            if self._streak(key) >= self.ctx.max_err:
                continue
            prep = st.funnel.prepare_item(item, key, self.ctx.real_work_suites)
            if prep is None or is_drain_reset_blocked(
                post_reset=self.ctx.post_reset, item=prep, key=key, state=st, cur=cur
            ):
                continue
            dec = self.ctx.engine.check_admission(
                prep["provider"],
                prep["upstream_model"],
                stakes="drain",
                active_drain_session=self.ctx.session,
                now=cur,
            )
            if dec.admitted:
                st.lane_cursors[lane] = (idx + 1) % n
                return prep, min_wait
            if not dec.tier_unavailable and dec.retry_after_seconds > 0:
                min_wait = min_optional_float(min_wait, dec.retry_after_seconds)
        return None, min_wait

    def _select_cloud(
        self, wave_tag: str, cur: datetime, cap: int
    ) -> tuple[list[_PickedItem], float | None]:
        lanes = self.exp_lanes if wave_tag == "expiring_first" else self.std_lanes
        active, min_wait = {lk for lk, _ in self.in_flight.values()}, None
        picked_list: list[_PickedItem] = []
        for lane, group in lanes.items():
            if lane in active:
                continue
            if len(picked_list) >= cap:
                break
            picked, wait_s = self._pick_lane(lane, group, cur)
            if picked is not None:
                picked_list.append((lane, wave_tag, picked))
            min_wait = min_optional_float(min_wait, wait_s)
        return picked_list, min_wait

    def _pick_local(self, cur: datetime, *, cloud_picked: bool) -> _PickedItem | None:
        st = self.state
        if not self.loc or "local_gpu" in {lk for lk, _ in self.in_flight.values()}:
            return None
        if not (cloud_picked or st.prev_local_ts != cur or self.ctx.max_iterations is not None):
            return None
        n, start = len(self.loc), st.loc_idx % len(self.loc)
        for offset in range(n):
            idx = (start + offset) % n
            cand = self.loc[idx]
            if self._streak(f"{cand['provider']}:{cand['upstream_model']}") < self.ctx.max_err:
                st.loc_idx, st.prev_local_ts = (idx + 1) % n, cur
                return ("local_gpu", "local", cand)
        return None

    def pick_ready(self, cur: datetime, cap: int) -> tuple[list[_PickedItem], float | None]:
        exp_active = any(w == "expiring_first" for _, w in self.in_flight.values())
        ready, min_wait = self._select_cloud("expiring_first", cur, cap)
        if not exp_active and not ready and cap > 0:
            std_ready, w2 = self._select_cloud("standard", cur, cap)
            ready.extend(std_ready)
            min_wait = min_optional_float(min_wait, w2)
        if len(ready) < cap and (loc := self._pick_local(cur, cloud_picked=bool(ready))):
            ready.append(loc)
        return ready, min_wait

    def submit(self, ready: Sequence[_PickedItem], cur: datetime) -> None:
        def _run_one(it: Mapping[str, Any]) -> _FutureResult:
            out, cost, res = run_drain_wave_item(
                self.ctx.engine,
                it,
                self.ctx.session,
                current=cur,
                post_reset=self.ctx.post_reset,
                job_runner=self.ctx.job_runner,
                streaks=self.state.streaks,
                max_err=self.ctx.max_err,
                lock=self.lock,
            )
            return it, out, cost, res

        self.state.waves += 1
        for lane, wave_tag, item in ready:
            self.in_flight[self.pool.submit(_run_one, item)] = (lane, wave_tag)
        if self.ctx.parallel > 1 and len(self.in_flight) > 1:
            self.state.conc_batches += 1

    def harvest(self, done: Iterable[Future[_FutureResult]]) -> None:
        interrupted: KeyboardInterrupt | None = None
        for fut in done:
            self.in_flight.pop(fut, None)
            try:
                self._record(fut.result())
            except KeyboardInterrupt as exc:
                interrupted = exc
        if interrupted is not None:
            raise interrupted

    def drain(self) -> None:
        while self.in_flight:
            done, _ = wait(self.in_flight, return_when=FIRST_COMPLETED)
            self.harvest(done)

    def cancel_all(self) -> None:
        for fut in [f for f in list(self.in_flight) if f.done() and not f.cancelled()]:
            self.in_flight.pop(fut, None)
            try:
                self._record(fut.result(timeout=0))
            except (KeyboardInterrupt, Exception):
                continue
        for fut in list(self.in_flight):
            fut.cancel()
        self.pool.shutdown(wait=False, cancel_futures=True)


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
    key, guard = f"{item['provider']}:{item['upstream_model']}", lock or threading.Lock()
    with guard:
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
    cost = float(res.get("cost_usd") or 0.0)
    with guard:
        if ok:
            streaks[key] = 0
            return "done", cost, res
        streaks[key] = streaks.get(key, 0) + 1
        return ("halted" if streaks[key] >= max_err else "failed"), cost, res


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
        sched.drain()
    except KeyboardInterrupt:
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
    now_fn, sleep_fn, state = clock or engine.now, sleeper or time.sleep, DrainWaveState()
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
