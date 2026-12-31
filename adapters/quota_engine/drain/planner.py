"""Offline / Sleep Window Drain planner and executor."""

from __future__ import annotations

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
from adapters.quota_engine.drain.helpers import diverse_checker_for_slot as _diverse_checker
from adapters.quota_engine.drain.helpers import is_scarce_quota as _is_scarce_quota
from adapters.quota_engine.drain.helpers import pick_budget_window as _pick_budget_window
from adapters.quota_engine.drain.helpers import slot_canonical_provider as _slot_provider
from adapters.quota_engine.drain.pacing import (
    load_bootstrap_sample_floor,
    load_warehouse_sample_counts,
    lookup_model_sample_count,
    plan_cloud_lane_bucket,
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


def _resolve_lane_budget(
    engine: UnifiedQuotaEngine, quota: Any, current: datetime
) -> tuple[datetime | None, int, int] | None:
    if engine.is_tier_unavailable(quota):
        return None
    for w_sc, w_spec in (
        *[("account", w) for w in quota.account_windows],
        *[("model", w) for w in quota.model_windows],
    ):
        engine.refresh_window(quota, w_sc, w_spec, current)
    picked = _pick_budget_window(quota)
    if picked is None:
        return None, 0, 0
    sc, spec, is_long = picked
    row = engine.refresh_window(quota, sc, spec, current)
    if row.get("tier_unavailable"):
        return None
    raw_lim = row.get("limit_value")
    lim = int(raw_lim if raw_lim is not None else (spec.limit if spec.limit is not None else 0))
    rem = max(0, lim - int(row.get("used_value") or 0))
    reset_dt = _compute_long_reset_dt(spec, quota, row, current) if is_long else None
    return reset_dt, rem, lim


def _cloud_lane_item(
    engine: UnifiedQuotaEngine,
    slot: Mapping[str, Any],
    *,
    ctx: Mapping[str, Any],
) -> tuple[str, dict[str, Any]] | None:
    sid, up = str(slot.get("model_id") or ""), str(slot.get("upstream_model") or "").strip()
    quota = engine.catalog.resolve(_slot_provider(slot), up)
    current = ctx["started"]
    budget = _resolve_lane_budget(engine, quota, current) if quota.free_tier_supported else None
    if budget is None:
        return None
    reset_dt, rem, lim = budget
    is_scarce = _is_scarce_quota(
        quota, engine.catalog.scarcity_policy.scarce_rpd_ceiling, current=current, engine=engine
    )
    sample_count = lookup_model_sample_count(
        ctx["sample_counts"], quota.provider_id, quota.upstream_model, raw_upstream_model=up
    )
    planned = plan_cloud_lane_bucket(
        quota,
        reset_dt=reset_dt,
        eff_stop=ctx["eff_stop"],
        remaining=rem,
        limit=lim,
        is_scarce_rpd=is_scarce,
        mode=str(ctx["mode"]),
        sample_count=sample_count,
        min_samples=int(ctx["min_samples"]),
        ignore_proportional_pacing=bool(ctx["ignore_proportional_pacing"]),
    )
    if planned is None:
        return None
    bucket, pacing = planned
    lane = (
        f"{quota.provider_id}:{quota.upstream_model}"
        if quota.limit_scope == "per_model"
        else quota.provider_id
    )
    return bucket, {
        "slot_id": sid,
        "provider": quota.provider_id,
        "upstream_model": quota.upstream_model,
        "limit_scope": quota.limit_scope,
        "lane_key": lane,
        "remaining_requests": rem,
        "limit_requests": lim,
        "is_scarce_rpd": is_scarce,
        "sample_count": sample_count,
        "reset_at_utc": to_iso_utc(reset_dt),
        "reset_countdown_local": format_reset_countdown_local(
            reset_dt, now=current, local_tz=ctx["local_tz"]
        ),
        **pacing,
    }


def _partition_lanes(
    engine: UnifiedQuotaEngine,
    models: Sequence[Mapping[str, Any]],
    *,
    ctx: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    local_lanes: list[dict[str, Any]] = []
    expiring: list[dict[str, Any]] = []
    standard: list[dict[str, Any]] = []
    for slot in models:
        sid = str(slot["model_id"])
        if _slot_provider(slot) == "local_gpu":
            local_lanes.append(
                {
                    "slot_id": sid,
                    "provider": "local_gpu",
                    "upstream_model": str(slot.get("upstream_model") or sid),
                    "endpoint_url": str(slot.get("endpoint_url") or "").strip() or None,
                    "lane_key": "local_gpu",
                    "checker_slot_id": _diverse_checker(slot, models),
                }
            )
            continue
        built = _cloud_lane_item(engine, slot, ctx=ctx)
        if built is None:
            continue
        bucket, item = built
        item["checker_slot_id"] = _diverse_checker(slot, models)
        (expiring if bucket == "expiring" else standard).append(item)
    expiring.sort(key=lambda r: (str(r.get("reset_at_utc") or ""), -int(r["remaining_requests"])))
    standard.sort(key=lambda r: (-int(r["remaining_requests"]), str(r["slot_id"])))
    return local_lanes, expiring, standard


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
    eligible = select_eligible_drain_models(models_catalog, cost_c)
    plan_ctx: dict[str, Any] = {
        "started": started_at_utc,
        "eff_stop": eff_stop,
        "local_tz": local_tz,
        "mode": mode,
        "sample_counts": sample_counts,
        "min_samples": min_samples,
        "ignore_proportional_pacing": ign_pace,
    }
    local_l, exp, std = _partition_lanes(engine, eligible, ctx=plan_ctx)
    disc_count = (
        merge_discovered_lanes(
            engine,
            eligible,
            exp,
            std,
            started=started_at_utc,
            eff_stop=eff_stop,
            local_tz=local_tz,
            resolve_budget_fn=_resolve_lane_budget,
            is_scarce_fn=_is_scarce_quota,
            diverse_checker_fn=_diverse_checker,
            opts=discovery_opts,
            all_catalog_models=models_catalog,
            mode=mode,
            min_samples=min_samples,
            ignore_proportional_pacing=ign_pace,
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
