"""Offline / Sleep Window Drain planner and executor."""

from __future__ import annotations

import functools
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

from adapters.quota_engine.clock_resets import (
    format_reset_countdown_local,
    next_window_reset_utc,
    parse_drain_window,
    parse_iso_utc,
    to_iso_utc,
)
from adapters.quota_engine.compat_bridge import add_drain_parser, handle_drain
from adapters.quota_engine.drain.discovery import merge_discovered_lanes
from adapters.quota_engine.drain.helpers import (
    _LONG_POLICIES,
    build_cloud_lane_item,
    partition_drain_lanes,
)
from adapters.quota_engine.drain.helpers import diverse_checker_for_slot as _diverse_checker
from adapters.quota_engine.drain.helpers import is_scarce_quota as _is_scarce_quota
from adapters.quota_engine.drain.helpers import pick_budget_window as _pick_budget_window
from adapters.quota_engine.drain.pacing import (
    load_bootstrap_sample_floor,
    load_warehouse_sample_counts,
)
from adapters.quota_engine.drain.preflight import (
    PREFLIGHT_OPT_KEYS,
    preflight_drain_cloud_credentials,
)
from adapters.quota_engine.drain.runner import (
    DrainJobRunner,
    execute_drain_waves,
    select_eligible_drain_models,
)
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_engine.report import write_morning_brief_file
from mprovenAI.harness.runtime_policy import redact_payload_values

DEFAULT_DRAIN_REPORTS_DIR = Path("ledger/drain_reports")


def _compute_long_reset_dt(
    spec: Any, quota: Any, row: Mapping[str, Any], current: datetime
) -> datetime | None:
    persisted_rst = parse_iso_utc(row.get("reset_at_utc"))
    if persisted_rst is not None and persisted_rst > current:
        return persisted_rst
    return next_window_reset_utc(
        spec.reset_policy,
        now=current,
        window_seconds=spec.window_seconds,
        tz_name=spec.timezone or quota.reset_timezone,
    )


def _iter_quota_windows(quota: Any) -> list[tuple[str, Any]]:
    return [
        *[("account", w) for w in quota.account_windows],
        *[("model", w) for w in quota.model_windows],
    ]


def _window_limit(row: Mapping[str, Any], spec: Any) -> int:
    raw_lim = row.get("limit_value")
    if raw_lim is not None:
        return int(raw_lim)
    return int(spec.limit) if spec.limit is not None else 0


def _window_blocked_for_plan(  # noqa: PLR0913
    row: Mapping[str, Any],
    *,
    spec: Any,
    quota: Any,
    current: datetime,
    eff_stop: datetime | None,
    use_post_reset_budget: bool,
) -> bool:
    if row.get("tier_unavailable"):
        return True
    blk = parse_iso_utc(row.get("blocked_until_utc"))
    if blk is None or blk <= current:
        return False
    if eff_stop is not None and blk >= eff_stop:
        return True
    if use_post_reset_budget or spec.reset_policy not in _LONG_POLICIES:
        return False
    eff_reset = _compute_long_reset_dt(spec, quota, row, current)
    return eff_reset is not None and blk >= eff_reset


def _resolve_lane_budget(
    engine: UnifiedQuotaEngine,
    quota: Any,
    current: datetime,
    *,
    eff_stop: datetime | None = None,
    use_post_reset_budget: bool = False,
) -> tuple[datetime | None, int, int] | None:
    if engine.is_tier_unavailable(quota):
        return None
    for w_sc, w_spec in _iter_quota_windows(quota):
        w_row = engine.refresh_window(quota, w_sc, w_spec, current)
        if _window_blocked_for_plan(
            w_row,
            spec=w_spec,
            quota=quota,
            current=current,
            eff_stop=eff_stop,
            use_post_reset_budget=use_post_reset_budget,
        ):
            return None
    picked = _pick_budget_window(quota)
    if picked is None:
        return None, 0, 0
    sc, spec, is_long = picked
    row = engine.refresh_window(quota, sc, spec, current)
    if row.get("tier_unavailable"):
        return None
    lim = _window_limit(row, spec)
    rem = max(0, lim - int(row.get("used_value") or 0))
    reset_dt = _compute_long_reset_dt(spec, quota, row, current) if is_long else None
    return reset_dt, rem, lim


def _cloud_lane_item(
    engine: UnifiedQuotaEngine, slot: Mapping[str, Any], *, ctx: Mapping[str, Any]
) -> tuple[str, dict[str, Any]] | None:
    resolve_fn = functools.partial(
        _resolve_lane_budget,
        eff_stop=ctx.get("eff_stop"),
        use_post_reset_budget=bool(ctx.get("use_post_reset_budget")),
    )
    return build_cloud_lane_item(
        engine,
        slot,
        ctx=ctx,
        resolve_budget_fn=resolve_fn,
        format_countdown_fn=format_reset_countdown_local,
    )


def _partition_lanes(
    engine: UnifiedQuotaEngine, models: Sequence[Mapping[str, Any]], *, ctx: Mapping[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    return partition_drain_lanes(
        engine, models, ctx=ctx, cloud_item_fn=_cloud_lane_item, diverse_checker_fn=_diverse_checker
    )


def build_drain_plan(  # noqa: PLR0913
    engine: UnifiedQuotaEngine,
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    *,
    mode: str = "mixed",
    started_at_utc: datetime,
    ends_at_utc: datetime,
    wake_buffer_minutes: int | None = None,
    use_post_reset_budget: bool | None = None,
    ignore_proportional_pacing: bool = False,
    max_cost_usd: float | None = None,
    local_tz: tzinfo | None = None,
    include_discovered_candidates: bool = True,
    **discovery_opts: Any,
) -> dict[str, Any]:
    """Plan expiring-quota-first cloud waves, untested discovery lanes, and local GPU lanes."""
    p = engine.catalog.offline_drain_policy
    wake_m = (
        p.default_wake_buffer_minutes
        if wake_buffer_minutes is None
        else max(0, int(wake_buffer_minutes))
    )
    post_r = (
        p.allow_post_reset_budget_by_default
        if use_post_reset_budget is None
        else bool(use_post_reset_budget)
    )
    ign_pace = bool(ignore_proportional_pacing)
    cost_c = p.default_max_cost_usd if max_cost_usd is None else max(0.0, float(max_cost_usd))
    eff_stop = max(started_at_utc, ends_at_utc - timedelta(minutes=wake_m))
    ws_root = discovery_opts.get("workspace_root")
    min_samples = load_bootstrap_sample_floor(ws_root)
    is_cal_mode = str(mode or "").strip().lower() in {"calibrate", "mixed"}
    sample_counts = (
        load_warehouse_sample_counts(
            ws_root, analytics_db_path=discovery_opts.get("analytics_db_path")
        )
        if is_cal_mode
        else {}
    )
    preflight_opts = {k: discovery_opts.pop(k) for k in PREFLIGHT_OPT_KEYS if k in discovery_opts}
    eligible = select_eligible_drain_models(models_catalog, cost_c)
    ready_models, skipped_unauth, resolved_backends = preflight_drain_cloud_credentials(
        eligible, **preflight_opts
    )
    plan_ctx: dict[str, Any] = {
        "started": started_at_utc,
        "eff_stop": eff_stop,
        "use_post_reset_budget": post_r,
        "local_tz": local_tz,
        "mode": mode,
        "sample_counts": sample_counts,
        "min_samples": min_samples,
        "ignore_proportional_pacing": ign_pace,
    }
    local_l, exp, std = _partition_lanes(engine, ready_models, ctx=plan_ctx)
    disc_budget_fn = functools.partial(
        _resolve_lane_budget, eff_stop=eff_stop, use_post_reset_budget=post_r
    )
    disc_count = (
        merge_discovered_lanes(
            engine,
            ready_models,
            exp,
            std,
            started=started_at_utc,
            eff_stop=eff_stop,
            local_tz=local_tz,
            resolve_budget_fn=disc_budget_fn,
            is_scarce_fn=_is_scarce_quota,
            diverse_checker_fn=_diverse_checker,
            opts=discovery_opts,
            all_catalog_models=models_catalog,
            mode=mode,
            min_samples=min_samples,
            ignore_proportional_pacing=ign_pace,
            max_cost_usd=cost_c,
        )
        if include_discovered_candidates and is_cal_mode
        else 0
    )
    return {
        "mode": mode,
        "started_at_utc": to_iso_utc(started_at_utc),
        "ends_at_utc": to_iso_utc(ends_at_utc),
        "effective_stop_utc": to_iso_utc(eff_stop),
        "wake_buffer_minutes": wake_m,
        "use_post_reset_budget": post_r,
        "ignore_proportional_pacing": ign_pace,
        "bootstrap_min_samples": min_samples,
        "max_cost_usd": cost_c,
        "max_consecutive_infra_errors_per_model": p.max_consecutive_infra_errors_per_model,
        "discovered_candidates_planned": disc_count,
        "expiring_first_wave": exp,
        "standard_cloud_wave": std,
        "local_lanes": local_l,
        "skipped_unauthenticated_slots": skipped_unauth,
        "resolved_secret_backends": resolved_backends,
        "concurrent_lane_keys": sorted({str(r["lane_key"]) for r in (*exp, *std, *local_l)}),
    }


def _execute_waves(  # noqa: PLR0913
    engine: UnifiedQuotaEngine,
    plan: Mapping[str, Any],
    session: Mapping[str, Any],
    **kw: Any,
) -> dict[str, Any]:
    return execute_drain_waves(engine, plan, session, **kw)


_DISCOVERY_PLAN_KEYS = (
    "provider_cache_path",
    "watchlist_path",
    "explore_state_path",
    "analytics_db_path",
    "retired_models_path",
    "workspace_root",
    *PREFLIGHT_OPT_KEYS,
)


def run_drain_session(  # noqa: PLR0913
    engine: UnifiedQuotaEngine,
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    *,
    mode: str = "mixed",
    for_duration: str | None = None,
    until_clock: str | None = None,
    until_reset: bool = False,
    wake_buffer_minutes: int | None = None,
    use_post_reset_budget: bool | None = None,
    ignore_proportional_pacing: bool = False,
    max_cost_usd: float | None = None,
    dry_run: bool = False,
    reports_dir: Path | None = None,
    job_runner: DrainJobRunner | None = None,
    clock: Callable[[], datetime] | None = None,
    sleeper: Callable[[float], None] | None = None,
    max_iterations: int | None = None,
    max_parallel_lanes: int | None = None,
    include_discovered_candidates: bool = True,
    now: datetime | float | int | None = None,
    local_tz: tzinfo | None = None,
    **extra_opts: Any,
) -> dict[str, Any]:
    """Plan and optionally execute an offline/sleep drain session, writing a Morning Brief."""
    eff_now = now if now is not None else (clock() if clock is not None else None)
    started, ends, wlabel = parse_drain_window(
        for_duration=for_duration,
        until_clock=until_clock,
        until_reset=until_reset,
        engine=engine,
        now=eff_now,
        local_tz=local_tz,
    )
    disc_opts = {k: extra_opts[k] for k in _DISCOVERY_PLAN_KEYS if k in extra_opts}
    plan = build_drain_plan(
        engine,
        models_catalog,
        mode=mode,
        started_at_utc=started,
        ends_at_utc=ends,
        wake_buffer_minutes=wake_buffer_minutes,
        use_post_reset_budget=use_post_reset_budget,
        ignore_proportional_pacing=ignore_proportional_pacing,
        max_cost_usd=max_cost_usd,
        local_tz=local_tz,
        include_discovered_candidates=include_discovered_candidates,
        **disc_opts,
    )
    sid = f"drain_{started.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    session: dict[str, Any] = {
        "session_id": sid,
        "mode": mode,
        "started_at_utc": plan["started_at_utc"],
        "ends_at_utc": plan["ends_at_utc"],
        "wake_buffer_seconds": int(plan["wake_buffer_minutes"]) * 60,
        "use_post_reset_budget": bool(plan["use_post_reset_budget"]),
        "ignore_proportional_pacing": bool(plan["ignore_proportional_pacing"]),
        "status": "dry_run" if dry_run else "running",
        "budget_plan": plan,
        "metrics": {"window_spec": wlabel, "interactive_reserve_restored": True},
        "updated_at_utc": plan["started_at_utc"],
    }
    engine.store.upsert_drain_session(session)
    if not dry_run:
        try:
            metrics = _execute_waves(
                engine,
                plan,
                session,
                job_runner=job_runner,
                clock=clock,
                sleeper=sleeper,
                max_iterations=max_iterations,
                max_parallel_lanes=max_parallel_lanes,
                **extra_opts,
            )
            session["status"] = "interrupted" if metrics.get("interrupted") else "completed"
        except KeyboardInterrupt:
            metrics = {
                "jobs_completed": 0,
                "interactive_reserve_restored": True,
                "interrupted": True,
            }
            session["status"] = "interrupted"
        session["metrics"] = {**metrics, "window_spec": wlabel}
        session["updated_at_utc"] = to_iso_utc((clock or engine.now)()) or plan["started_at_utc"]
        engine.store.upsert_drain_session(session)
    brief = (
        write_morning_brief_file(session, reports_dir=reports_dir or DEFAULT_DRAIN_REPORTS_DIR)
        if (reports_dir is not None or not dry_run)
        else None
    )
    return dict(
        redact_payload_values(
            {**session, "morning_brief_path": brief, "catalogs_mutated": False}, redact_pii=True
        )
    )


__all__ = [
    "DEFAULT_DRAIN_REPORTS_DIR",
    "DrainJobRunner",
    "add_drain_parser",
    "build_drain_plan",
    "handle_drain",
    "parse_drain_window",
    "run_drain_session",
]
