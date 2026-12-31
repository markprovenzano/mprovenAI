"""Event-driven drain lane scheduler with fair rotation, backfill, and safe teardown."""

from __future__ import annotations

import threading
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from adapters.quota_engine.clock_resets import parse_iso_utc
from adapters.quota_engine.drain.budget_ledger import SessionBudgetLedger
from adapters.quota_engine.drain.funnel import DrainWaveState
from adapters.quota_engine.drain.helpers import is_drain_reset_blocked, min_optional_float
from adapters.quota_engine.drain.modes import DrainJobRunner
from adapters.quota_engine.engine import UnifiedQuotaEngine

_FutureResult = tuple[Mapping[str, Any], str, float, Mapping[str, Any]]
_PickedItem = tuple[str, str, Mapping[str, Any]]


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
    started_at: datetime | None = None
    ignore_proportional_pacing: bool = False
    mode: str = "mixed"
    advisory_sample_target: int | None = None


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
    wave_lane_cursors: dict[str, int] = field(default_factory=dict)
    cloud_since_local: int = 0
    loc_active_idx: int | None = None
    loc_block_start: datetime | None = None
    loc_block_end: datetime | None = None
    loc_block_dispatches: int = 0
    loc_block_slice_count: int | None = None
    loc_cycle_visited: set[int] = field(default_factory=set)
    budgets: SessionBudgetLedger = field(default_factory=SessionBudgetLedger)

    def _streak(self, key: str) -> int:
        with self.lock:
            return self.state.streaks.get(key, 0)

    def _record(self, outcome: _FutureResult) -> None:
        item, out, cost, res = outcome
        self.budgets.settle(item, out, res)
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
        self, lane: str, group: list[Mapping[str, Any]], cur: datetime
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
            prep = self.budgets.transition_if_reset(self.ctx, group, idx, prep, cur)
            if prep is None or not self.budgets.is_open(prep):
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
        self, wave_tag: str, cur: datetime, cap: int, excluded: set[str]
    ) -> tuple[list[_PickedItem], float | None]:
        lanes = self.exp_lanes if wave_tag == "expiring_first" else self.std_lanes
        if not lanes or cap <= 0:
            return [], None
        keys = list(lanes.keys())
        n, start = len(keys), self.wave_lane_cursors.get(wave_tag, 0) % len(keys)
        picked_list: list[_PickedItem] = []
        min_wait: float | None = None
        last_idx: int | None = None
        for offset in range(n):
            idx = (start + offset) % n
            lane = keys[idx]
            if lane in excluded:
                continue
            picked, wait_s = self._pick_lane(lane, lanes[lane], cur)
            min_wait = min_optional_float(min_wait, wait_s)
            if picked is not None:
                picked_list.append((lane, wave_tag, picked))
                excluded.add(lane)
                last_idx = idx
                if len(picked_list) >= cap:
                    break
        if last_idx is not None:
            self.wave_lane_cursors[wave_tag] = (last_idx + 1) % n
        return picked_list, min_wait

    def _local_turn_due(self) -> bool:
        if not self.loc or "local_gpu" in {lk for lk, _ in self.in_flight.values()}:
            return False
        cloud_total = len(set(self.exp_lanes) | set(self.std_lanes))
        return cloud_total > 0 and self.cloud_since_local >= max(
            1, min(cloud_total, self.ctx.parallel)
        )

    def _healthy_local_indices(self) -> list[int]:
        return [
            idx
            for idx, cand in enumerate(self.loc)
            if self._streak(f"{cand['provider']}:{cand['upstream_model']}") < self.ctx.max_err
        ]

    def _next_healthy_local_idx(self, healthy: Sequence[int]) -> int:
        if self.loc_active_idx is None:
            return healthy[0]
        healthy_set, n = set(healthy), len(self.loc)
        for offset in range(1, n + 1):
            cand_idx = (self.loc_active_idx + offset) % n
            if cand_idx in healthy_set:
                return cand_idx
        return healthy[0]

    def _local_block_elapsed(self, cur: datetime) -> bool:
        if self.loc_block_end is not None and cur >= self.loc_block_end:
            return True
        if self.loc_block_slice_count is None:
            return False
        if self.loc_block_dispatches < self.loc_block_slice_count:
            return False
        return self.loc_block_end is None or cur == self.loc_block_start

    def _start_local_block(self, idx: int, cur: datetime, healthy: Sequence[int]) -> None:
        self.loc_active_idx = idx
        self.loc_block_start = cur
        self.loc_block_dispatches = 0
        remaining_healthy = [i for i in healthy if i not in self.loc_cycle_visited]
        if idx not in remaining_healthy:
            self.loc_cycle_visited.clear()
            remaining_healthy = list(healthy)
        self.loc_cycle_visited.add(idx)
        slots_left = max(1, len(remaining_healthy))
        stop = self.ctx.eff_stop
        anchor = self.ctx.started_at if self.ctx.started_at is not None else cur
        if stop is not None and stop > anchor and cur < stop:
            rem_s = max(0.0, (stop - cur).total_seconds())
            self.loc_block_end = cur + timedelta(seconds=rem_s / slots_left)
        else:
            self.loc_block_end = None
        if self.ctx.max_iterations is not None:
            rem_iters = max(
                1, self.ctx.max_iterations - (self.state.dispatched + len(self.in_flight))
            )
            self.loc_block_slice_count = max(1, (rem_iters + slots_left - 1) // slots_left)
        else:
            self.loc_block_slice_count = None

    def _pick_local(self, cur: datetime, *, cloud_active: bool) -> _PickedItem | None:
        st = self.state
        if not self.loc or "local_gpu" in {lk for lk, _ in self.in_flight.values()}:
            return None
        if not (cloud_active or st.prev_local_ts != cur or self.ctx.max_iterations is not None):
            return None
        healthy = self._healthy_local_indices()
        if not healthy:
            return None
        need_rotate = (
            self.loc_active_idx is None
            or self.loc_active_idx not in healthy
            or self._local_block_elapsed(cur)
        )
        if need_rotate:
            self._start_local_block(self._next_healthy_local_idx(healthy), cur, healthy)
        active = self.loc_active_idx if self.loc_active_idx is not None else healthy[0]
        self.loc_block_dispatches += 1
        st.loc_idx, st.prev_local_ts = active, cur
        return ("local_gpu", "local", self.loc[active])

    def _fill_cloud_waves(
        self, cur: datetime, cap: int, excluded: set[str]
    ) -> tuple[list[_PickedItem], float | None]:
        ready, min_wait = self._select_cloud("expiring_first", cur, cap, excluded)
        if (rem := cap - len(ready)) > 0:
            std_ready, w2 = self._select_cloud("standard", cur, rem, excluded)
            ready.extend(std_ready)
            min_wait = min_optional_float(min_wait, w2)
        self.cloud_since_local += len(ready)
        return ready, min_wait

    def pick_ready(self, cur: datetime, cap: int) -> tuple[list[_PickedItem], float | None]:
        if cap <= 0:
            return [], None
        excluded = {lk for lk, _ in self.in_flight.values()}
        ready: list[_PickedItem] = []
        if self._local_turn_due() and (loc := self._pick_local(cur, cloud_active=True)):
            ready.append(loc)
            excluded.add("local_gpu")
            self.cloud_since_local = 0
        cloud_ready, min_wait = self._fill_cloud_waves(cur, cap - len(ready), excluded)
        ready.extend(cloud_ready)
        if len(ready) < cap and "local_gpu" not in excluded:
            has_cloud = bool(cloud_ready) or any(
                lk != "local_gpu" for lk, _ in self.in_flight.values()
            )
            if loc := self._pick_local(cur, cloud_active=has_cloud):
                ready.append(loc)
                self.cloud_since_local = 0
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
            self.budgets.reserve(item)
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


__all__ = ["_Sched", "_WaveCtx", "run_drain_wave_item"]
