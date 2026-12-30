"""Multi-wave concurrent offline drain loop executor."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.quota_engine.clock_resets import parse_iso_utc
from adapters.quota_engine.drain_modes import (
    DEFAULT_DRAIN_TRACE_LOG,
    DrainJobRunner,
    build_default_drain_job_runner,
    project_drain_warehouse,
    select_eligible_drain_models,
)
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_parts.trickle import resolve_default_max_concurrency


@dataclass
class _WaveState:
    done: int = 0
    skipped: int = 0
    spent: float = 0.0
    dispatched: int = 0
    waves: int = 0
    conc_batches: int = 0
    cal_trials: int = 0
    loc_idx: int = 0
    prev_local_ts: datetime | None = None
    halted: list[str] = field(default_factory=list)
    streaks: dict[str, int] = field(default_factory=dict)
    by_prov: dict[str, int] = field(default_factory=dict)
    by_model: dict[str, int] = field(default_factory=dict)
    resets: set[str] = field(default_factory=set)
    post_reset_seen: set[str] = field(default_factory=set)

    def note(self, item: Mapping[str, Any], out: str, cost: float, res: Mapping[str, Any]) -> None:
        if out == "done":
            self.done += 1
            self.spent += cost
            prov, mkey = str(item["provider"]), f"{item['provider']}:{item['upstream_model']}"
            self.by_prov[prov] = self.by_prov.get(prov, 0) + 1
            self.by_model[mkey] = self.by_model.get(mkey, 0) + 1
            self.cal_trials += int(res.get("trials_recorded") or 0)
        elif out == "halted":
            self.halted.append(f"{item['provider']}:{item['upstream_model']}")

    def metrics(self, projected: int) -> dict[str, Any]:
        return {
            "jobs_completed": self.done,
            "post_reset_skipped": self.skipped,
            "infra_halted_models": self.halted,
            "estimated_cost_usd": round(self.spent, 6),
            "calls_by_provider": self.by_prov,
            "calls_by_model": self.by_model,
            "resets_crossed": sorted(self.resets),
            "waves_executed": self.waves,
            "concurrent_batches_executed": self.conc_batches,
            "warehouse_trials_projected": projected,
            "interactive_reserve_restored": True,
        }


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
    engine.record_call_result(
        item["provider"],
        item["upstream_model"],
        status_code=int(res.get("status_code") or (200 if ok else 503)),
        headers=res.get("headers"),
        error_body=str(res.get("error_body") or "") if not ok else None,
        total_tokens=int(res.get("total_tokens") or 0),
        succeeded=ok,
        now=current,
    )
    with lock or threading.Lock():
        if ok:
            streaks[key] = 0
            return "done", float(res.get("cost_usd") or 0.0), res
        streaks[key] = streaks.get(key, 0) + 1
        return ("halted" if streaks[key] >= max_err else "failed"), 0.0, res


def _select_cloud(
    ctx: _WaveCtx, items: Sequence[Mapping[str, Any]], state: _WaveState, cur: datetime
) -> tuple[list[Mapping[str, Any]], float | None]:
    batch: list[Mapping[str, Any]] = []
    lanes: set[str] = set()
    min_wait: float | None = None
    for item in items:
        key = f"{item['provider']}:{item['upstream_model']}"
        if state.streaks.get(key, 0) >= ctx.max_err:
            continue
        if (rdt := parse_iso_utc(item.get("reset_at_utc"))) and cur >= rdt:
            state.resets.add(f"{key}@{item['reset_at_utc']}")
            if not ctx.post_reset:
                if key not in state.post_reset_seen:
                    state.post_reset_seen.add(key)
                    state.skipped += 1
                continue
        lane = str(item.get("lane_key") or key)
        if lane in lanes:
            continue
        dec = ctx.engine.check_admission(
            item["provider"],
            item["upstream_model"],
            stakes="drain",
            active_drain_session=ctx.session,
            now=cur,
        )
        if dec.admitted:
            lanes.add(lane)
            batch.append(item)
        elif not dec.tier_unavailable and dec.retry_after_seconds > 0:
            min_wait = (
                dec.retry_after_seconds
                if min_wait is None
                else min(min_wait, dec.retry_after_seconds)
            )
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
        wait_s = wait_s if w2 is None else (w2 if wait_s is None else min(wait_s, w2))
    if loc and (batch or state.prev_local_ts != cur or ctx.max_iterations is not None):
        cand = loc[state.loc_idx % len(loc)]
        if state.streaks.get(f"{cand['provider']}:{cand['upstream_model']}", 0) < ctx.max_err:
            batch.append(cand)
            state.loc_idx += 1
            state.prev_local_ts = cur
    return batch, wait_s


def _dispatch(
    ctx: _WaveCtx, batch: Sequence[Mapping[str, Any]], state: _WaveState, cur: datetime
) -> list[tuple[Mapping[str, Any], str, float, Mapping[str, Any]]]:
    lock = threading.Lock()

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
        with ThreadPoolExecutor(max_workers=min(ctx.parallel, len(batch))) as pool:
            return [f.result() for f in [pool.submit(_one, it) for it in batch]]
    return [_one(it) for it in batch]


def _at_stop(ctx: _WaveCtx, state: _WaveState, cur: datetime) -> bool:
    return (
        (ctx.eff_stop is not None and cur >= ctx.eff_stop)
        or (ctx.max_iterations is not None and state.dispatched >= ctx.max_iterations)
        or (ctx.max_cost > 0.0 and state.spent >= ctx.max_cost)
    )


def _run_single_pass(
    ctx: _WaveCtx,
    ordered: Sequence[Mapping[str, Any]],
    state: _WaveState,
    now_fn: Callable[[], datetime],
) -> dict[str, Any]:
    for item in ordered:
        cur = now_fn()
        if _at_stop(ctx, state, cur):
            break
        if (rdt := parse_iso_utc(item.get("reset_at_utc"))) and cur >= rdt:
            state.resets.add(f"{item['provider']}:{item['upstream_model']}@{item['reset_at_utc']}")
        _, out, cost, res = _dispatch(ctx, [item], state, cur)[0]
        state.skipped += int(out == "post_reset_skip")
        state.note(item, out, cost, res)
    state.waves = int(bool(state.done or state.skipped))
    return state.metrics(0)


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
        for item, out, cost, res in _dispatch(ctx, batch, state, cur):
            state.dispatched += 1
            state.note(item, out, cost, res)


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
    single_pass_default: bool = False,
    warehouse_projector: Callable[[], Mapping[str, Any]] | None = None,
    trajectory_log_path: Path | str | None = None,
) -> dict[str, Any]:
    """Run multi-wave concurrent drain loop honoring wake buffer, resets, and cost caps."""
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
    if (
        single_pass_default
        and max_parallel_lanes is None
        and max_iterations is None
        and sleeper is None
    ):
        return _run_single_pass(ctx, (*waves[0], *waves[1], *waves[2]), state, now_fn)
    _run_multi_wave(ctx, waves, state, now_fn, sleep_fn)
    do_proj = str(plan.get("mode") or "") in {"calibrate", "mixed"} and (
        state.cal_trials > 0 or warehouse_projector is not None
    )
    proj = (
        project_drain_warehouse(
            trajectory_log_path=trajectory_log_path, warehouse_projector=warehouse_projector
        )
        if do_proj
        else 0
    )
    return state.metrics(proj)


__all__ = [
    "DEFAULT_DRAIN_TRACE_LOG",
    "DrainJobRunner",
    "build_default_drain_job_runner",
    "execute_drain_waves",
    "project_drain_warehouse",
    "run_drain_wave_item",
    "select_eligible_drain_models",
]
