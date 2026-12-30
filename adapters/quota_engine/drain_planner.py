"""Offline / Sleep Window Drain planner and executor."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

from adapters.model_check_parts.model_lineage import (
    canonical_provider_key,
    evaluate_slot_pair_diversity,
)
from adapters.quota_engine.clock_resets import (
    format_reset_countdown_local,
    next_window_reset_utc,
    parse_drain_window,
    parse_iso_utc,
    to_iso_utc,
    utc_now,
)
from adapters.quota_engine.compat_bridge import add_drain_parser, handle_drain
from adapters.quota_engine.drain_runner import (
    DrainJobRunner,
    execute_drain_waves,
    select_eligible_drain_models,
)
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_engine.report import write_morning_brief_file
from mprovenAI.harness.runtime_policy import redact_payload_values

DEFAULT_DRAIN_REPORTS_DIR = Path("ledger/drain_reports")
_LONG_POLICIES: frozenset[str] = frozenset({"calendar_midnight_tz", "calendar_month_utc"})


def _slot_provider(slot: Mapping[str, Any]) -> str:
    ep = str(slot.get("endpoint_url") or "").strip() or None
    return canonical_provider_key(
        str(slot.get("provider") or ""), slot_id=str(slot.get("model_id") or ""), endpoint_url=ep
    )


def _diverse_checker(drafter: Mapping[str, Any], pool: Sequence[Mapping[str, Any]]) -> str | None:
    mid = drafter.get("model_id")
    for cand in pool:
        if cand.get("model_id") != mid and not evaluate_slot_pair_diversity(drafter, cand):
            return str(cand["model_id"])
    return None


def _pick_budget_window(quota: Any) -> tuple[str, Any, bool] | None:
    windows = [("account", w) for w in quota.account_windows] + [
        ("model", w) for w in quota.model_windows
    ]
    longs = [
        (sc, w) for sc, w in windows if w.reset_policy in _LONG_POLICIES and w.limit is not None
    ]
    pool = longs or [(sc, w) for sc, w in windows if w.limit is not None]
    if not pool:
        return None
    sc, spec = min(pool, key=lambda p: p[1].limit if p[1].limit is not None else 10**9)
    return sc, spec, bool(longs)


def _resolve_lane_budget(
    engine: UnifiedQuotaEngine, quota: Any, current: datetime
) -> tuple[datetime | None, int, int] | None:
    picked = _pick_budget_window(quota)
    if picked is None:
        return None, 0, 0
    sc, spec, is_long = picked
    skey = quota.provider_id if sc == "account" else quota.upstream_model
    row = engine.store.get_window(quota.provider_id, sc, skey, spec.window_name) or {}
    if row.get("tier_unavailable"):
        return None
    raw_lim = row.get("limit_value")
    lim = int(raw_lim if raw_lim is not None else (spec.limit if spec.limit is not None else 0))
    rem = max(0, lim - int(row.get("used_value") or 0))
    reset_dt = (
        parse_iso_utc(row.get("reset_at_utc"))
        or next_window_reset_utc(
            spec.reset_policy, now=current, tz_name=spec.timezone or quota.reset_timezone
        )
        if is_long
        else None
    )
    return reset_dt, rem, lim


def _is_scarce_window(w: Any, ceiling: int, now: datetime) -> bool:
    if w.reset_policy not in _LONG_POLICIES or w.metric != "requests" or w.limit is None:
        return False
    if w.limit <= 0:
        return True
    if w.reset_policy == "calendar_month_utc":
        reset_dt = next_window_reset_utc("calendar_month_utc", now=now)
        days = max(1.0, (reset_dt - now).total_seconds() / 86400.0) if reset_dt else 1.0
        return (float(w.limit) / days) <= float(ceiling)
    return w.limit <= ceiling


def _is_scarce_quota(quota: Any, ceiling: int, *, current: datetime | None = None) -> bool:
    now = utc_now(current)
    return any(
        _is_scarce_window(w, ceiling, now) for w in (*quota.account_windows, *quota.model_windows)
    )


def _cloud_lane_item(
    engine: UnifiedQuotaEngine,
    slot: Mapping[str, Any],
    *,
    current: datetime,
    local_tz: tzinfo | None,
) -> dict[str, Any] | None:
    sid = str(slot.get("model_id") or "")
    up = str(slot.get("upstream_model") or "").strip()
    quota = engine.catalog.resolve(_slot_provider(slot), up)
    budget = _resolve_lane_budget(engine, quota, current) if quota.free_tier_supported else None
    if budget is None:
        return None
    reset_dt, rem, lim = budget
    is_pm = quota.limit_scope == "per_model"
    lane = f"{quota.provider_id}:{quota.upstream_model}" if is_pm else quota.provider_id
    return {
        "slot_id": sid,
        "provider": quota.provider_id,
        "upstream_model": quota.upstream_model,
        "limit_scope": quota.limit_scope,
        "lane_key": lane,
        "remaining_requests": rem,
        "limit_requests": lim,
        "is_scarce_rpd": _is_scarce_quota(
            quota, engine.catalog.scarcity_policy.scarce_rpd_ceiling, current=current
        ),
        "reset_at_utc": to_iso_utc(reset_dt),
        "reset_countdown_local": format_reset_countdown_local(
            reset_dt, now=current, local_tz=local_tz
        ),
    }


def _partition_lanes(
    engine: UnifiedQuotaEngine,
    models: Sequence[Mapping[str, Any]],
    *,
    started: datetime,
    eff_stop: datetime,
    local_tz: tzinfo | None,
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
                    "lane_key": "local_gpu",
                    "checker_slot_id": _diverse_checker(slot, models),
                }
            )
            continue
        item = _cloud_lane_item(engine, slot, current=started, local_tz=local_tz)
        if item is None:
            continue
        item["checker_slot_id"] = _diverse_checker(slot, models)
        rdt = parse_iso_utc(item.get("reset_at_utc"))
        if rdt is not None and rdt < eff_stop:
            expiring.append(item)
        elif not item.get("is_scarce_rpd"):
            standard.append(item)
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
    max_cost_usd: float | None = None,
    local_tz: tzinfo | None = None,
) -> dict[str, Any]:
    """Plan expiring-quota-first cloud waves and continuous local GPU lanes."""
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
    cost_c = p.default_max_cost_usd if max_cost_usd is None else max(0.0, float(max_cost_usd))
    eff_stop = max(started_at_utc, ends_at_utc - timedelta(minutes=wake_m))
    local_l, exp, std = _partition_lanes(
        engine,
        select_eligible_drain_models(models_catalog, cost_c),
        started=started_at_utc,
        eff_stop=eff_stop,
        local_tz=local_tz,
    )
    return {
        "mode": mode,
        "started_at_utc": to_iso_utc(started_at_utc),
        "ends_at_utc": to_iso_utc(ends_at_utc),
        "effective_stop_utc": to_iso_utc(eff_stop),
        "wake_buffer_minutes": wake_m,
        "use_post_reset_budget": post_r,
        "max_cost_usd": cost_c,
        "max_consecutive_infra_errors_per_model": p.max_consecutive_infra_errors_per_model,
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
    max_cost_usd: float | None = None,
    dry_run: bool = False,
    reports_dir: Path | None = None,
    job_runner: DrainJobRunner | None = None,
    clock: Callable[[], datetime] | None = None,
    sleeper: Callable[[float], None] | None = None,
    max_iterations: int | None = None,
    max_parallel_lanes: int | None = None,
    warehouse_projector: Callable[[], Mapping[str, Any]] | None = None,
    trajectory_log_path: Path | str | None = None,
    now: datetime | float | int | None = None,
    local_tz: tzinfo | None = None,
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
    plan = build_drain_plan(
        engine,
        models_catalog,
        mode=mode,
        started_at_utc=started,
        ends_at_utc=ends,
        wake_buffer_minutes=wake_buffer_minutes,
        use_post_reset_budget=use_post_reset_budget,
        max_cost_usd=max_cost_usd,
        local_tz=local_tz,
    )
    sid = f"drain_{started.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    session: dict[str, Any] = {
        "session_id": sid,
        "mode": mode,
        "started_at_utc": plan["started_at_utc"],
        "ends_at_utc": plan["ends_at_utc"],
        "wake_buffer_seconds": int(plan["wake_buffer_minutes"]) * 60,
        "use_post_reset_budget": bool(plan["use_post_reset_budget"]),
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
                warehouse_projector=warehouse_projector,
                trajectory_log_path=trajectory_log_path,
            )
            session["status"] = "completed"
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
