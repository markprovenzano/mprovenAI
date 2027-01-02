"""Autonomous untested-candidate discovery selection for offline drain planning."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any

from adapters.model_check_parts.model_lineage import canonical_provider_key
from adapters.quota_engine.clock_resets import format_reset_countdown_local, to_iso_utc
from adapters.quota_engine.drain.discovery_index import (
    all_catalog_entries as _all_catalog_entries,
)
from adapters.quota_engine.drain.discovery_index import (
    base_slot_by_canonical_provider as _base_slot_by_canonical_provider,
)
from adapters.quota_engine.drain.discovery_index import (
    expand_cataloged_aliases as _expand_cataloged_aliases,
)
from adapters.quota_engine.drain.discovery_index import (
    index_cataloged_by_canonical as _index_cataloged_by_canonical,
)
from adapters.quota_engine.drain.discovery_index import (
    load_funnel_excluded_warehouse_keys as _load_funnel_excluded_warehouse_keys,
)
from adapters.quota_engine.drain.helpers import (
    diverse_checker_for_slot,
    is_scarce_quota,
    pick_budget_window,
    slot_canonical_provider,
)
from adapters.quota_engine.drain.pacing import (
    load_bootstrap_sample_floor,
    plan_cloud_lane_bucket,
)
from adapters.quota_engine.engine import UnifiedQuotaEngine

BudgetResolver = Callable[
    [UnifiedQuotaEngine, Any, datetime], tuple[datetime | None, int, int] | None
]


def _candidate_lane_item(
    engine: UnifiedQuotaEngine,
    base_slot: Mapping[str, Any],
    candidate_upstream: str,
    eligible_models: Sequence[Mapping[str, Any]],
    ctx: Mapping[str, Any],
) -> tuple[str, dict[str, Any]] | None:
    canon_prov = slot_canonical_provider(base_slot)
    quota = engine.catalog.resolve(canon_prov, candidate_upstream)
    started = ctx["started"]
    budget = ctx["resolve_budget_fn"](engine, quota, started) if quota.free_tier_supported else None
    if budget is None:
        return None
    reset_dt, rem, lim = budget
    is_scarce = ctx["is_scarce_fn"](
        quota, engine.catalog.scarcity_policy.scarce_rpd_ceiling, current=started, engine=engine
    )
    planned = plan_cloud_lane_bucket(
        quota,
        reset_dt=reset_dt,
        eff_stop=ctx["eff_stop"],
        remaining=rem,
        limit=lim,
        is_scarce_rpd=is_scarce,
        mode=str(ctx.get("mode") or "calibrate"),
        sample_count=0,
        min_samples=int(ctx["min_samples"]),
        ignore_proportional_pacing=bool(ctx.get("ignore_proportional_pacing")),
        is_discovered_candidate=True,
    )
    if planned is None:
        return None
    bucket, pacing = planned
    lane = (
        f"{quota.provider_id}:discovery" if quota.limit_scope == "per_model" else quota.provider_id
    )
    pseudo_slot = {**base_slot, "upstream_model": candidate_upstream}
    return bucket, {
        "slot_id": str(base_slot["model_id"]),
        "provider": quota.provider_id,
        "upstream_model": candidate_upstream,
        "upstream_model_override": candidate_upstream,
        "limit_scope": quota.limit_scope,
        "lane_key": lane,
        "remaining_requests": rem,
        "limit_requests": lim,
        "is_scarce_rpd": is_scarce,
        "reset_at_utc": to_iso_utc(reset_dt),
        "reset_countdown_local": format_reset_countdown_local(
            reset_dt, now=started, local_tz=ctx["local_tz"]
        ),
        "checker_slot_id": ctx["diverse_checker_fn"](pseudo_slot, eligible_models),
        "is_discovered_candidate": True,
        "funnel_stage": "screen",
        **pacing,
    }


def _collect_provider_candidates(  # noqa: PLR0913, PLR0917
    engine: UnifiedQuotaEngine,
    raw_prov: str,
    canon_prov: str,
    entry: Mapping[str, Any],
    base_slot: Mapping[str, Any],
    eligible_models: Sequence[Mapping[str, Any]],
    *,
    ctx: Mapping[str, Any],
    seen: set[tuple[str, str]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    raw_disc, raw_meta = entry.get("discovered_models"), entry.get("discovered_model_metadata")
    discovered = (
        [str(m).strip() for m in raw_disc if str(m).strip()] if isinstance(raw_disc, list) else []
    )
    raw_cat = ctx["cataloged_map"].get(raw_prov, set()) | ctx["cataloged_map"].get(
        canon_prov, set()
    )
    buckets = ctx["partition_fn"](
        raw_prov,
        discovered,
        raw_meta if isinstance(raw_meta, Mapping) else {},
        cataloged=_expand_cataloged_aliases(engine, canon_prov, raw_cat),
        retired=(
            ctx["retired_map"].get(raw_prov, set()) | ctx["retired_map"].get(canon_prov, set())
        ),
        watchlisted_or_excluded=ctx["wl_excl"],
        evaluated=ctx["evaluated"],
        catalogs_dir=ctx["cat_dir"],
    )
    expiring: list[dict[str, Any]] = []
    standard: list[dict[str, Any]] = []
    free_only = float(ctx.get("max_cost_usd") or 0.0) <= 0.0
    for cand in buckets["untested_chat_candidates"]:
        if free_only and not engine.catalog.is_free_discovery_model(canon_prov, cand):
            continue
        dedup_key = (canon_prov, engine.catalog.resolve(canon_prov, cand).upstream_model)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        if (
            built := _candidate_lane_item(engine, base_slot, cand, eligible_models, ctx)
        ) is not None:
            (expiring if built[0] == "expiring" else standard).append(built[1])
    return expiring, standard


def collect_drain_discovery_candidates(  # noqa: PLR0913
    engine: UnifiedQuotaEngine,
    eligible_models: Sequence[Mapping[str, Any]],
    *,
    started: datetime,
    eff_stop: datetime,
    local_tz: tzinfo | None,
    resolve_budget_fn: BudgetResolver,
    is_scarce_fn: Callable[..., bool],
    diverse_checker_fn: Callable[[Mapping[str, Any], Sequence[Mapping[str, Any]]], str | None],
    all_catalog_models: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    provider_cache_path: Path | str | None = None,
    watchlist_path: Path | str | None = None,
    explore_state_path: Path | str | None = None,
    analytics_db_path: Path | str | None = None,
    retired_models_path: Path | str | None = None,
    workspace_root: Path | None = None,
    mode: str = "calibrate",
    min_samples: int | None = None,
    ignore_proportional_pacing: bool = False,
    max_cost_usd: float = 0.0,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Draw untested chat-capable candidates from the 24h discovery cache with quota guards."""
    from adapters.onboarding_parts.provider_cache import (  # noqa: PLC0415
        load_provider_models_cache,
        resolve_provider_cache_path,
    )
    from adapters.onboarding_parts.provider_probe_helpers import (  # noqa: PLC0415
        collect_cataloged_and_retired,
        load_watchlisted_and_excluded_keys,
        partition_discovered_models,
    )

    root = workspace_root or Path(".")
    cache_path = resolve_provider_cache_path(provider_cache_path, workspace_root=root)
    if cache_path is None or not cache_path.is_file():
        return [], []
    providers_map = load_provider_models_cache(cache_path).get("providers")
    if not isinstance(providers_map, Mapping) or not providers_map:
        return [], []
    base_by_prov = _base_slot_by_canonical_provider(eligible_models)
    ret_p = (
        Path(retired_models_path) if retired_models_path else root / "catalogs/models_retired.json"
    )
    full_catalog = _all_catalog_entries(eligible_models, all_catalog_models)
    cataloged_map, retired_map = collect_cataloged_and_retired(full_catalog, None, ret_p)
    _index_cataloged_by_canonical(cataloged_map, full_catalog)
    cat_dir = root / "catalogs"
    ctx: dict[str, Any] = {
        "cataloged_map": cataloged_map,
        "retired_map": retired_map,
        "partition_fn": partition_discovered_models,
        "wl_excl": load_watchlisted_and_excluded_keys(
            root, watchlist_path=watchlist_path, explore_state_path=explore_state_path
        ),
        "evaluated": _load_funnel_excluded_warehouse_keys(
            root, analytics_db_path=analytics_db_path
        ),
        "cat_dir": cat_dir if cat_dir.is_dir() else None,
        "started": started,
        "eff_stop": eff_stop,
        "local_tz": local_tz,
        "resolve_budget_fn": resolve_budget_fn,
        "is_scarce_fn": is_scarce_fn,
        "diverse_checker_fn": diverse_checker_fn,
        "mode": mode,
        "min_samples": int(min_samples)
        if min_samples is not None
        else load_bootstrap_sample_floor(root),
        "ignore_proportional_pacing": bool(ignore_proportional_pacing),
        "max_cost_usd": max(0.0, float(max_cost_usd)),
    }
    expiring: list[dict[str, Any]] = []
    standard: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for raw_key, entry in sorted(providers_map.items()):
        if not isinstance(entry, Mapping) or not entry.get("reachable"):
            continue
        raw_prov = str(entry.get("provider") or "").strip() or str(raw_key).split("|", 1)[0].strip()
        canon_prov = canonical_provider_key(
            raw_prov, endpoint_url=str(entry.get("endpoint_url") or "").strip() or None
        )
        if (base_slot := base_by_prov.get(canon_prov)) is None:
            continue
        exp_i, std_i = _collect_provider_candidates(
            engine, raw_prov, canon_prov, entry, base_slot, eligible_models, ctx=ctx, seen=seen
        )
        expiring.extend(exp_i)
        standard.extend(std_i)
    return expiring, standard


def merge_discovered_lanes(  # noqa: PLR0913
    engine: UnifiedQuotaEngine,
    eligible_models: Sequence[Mapping[str, Any]],
    exp: list[dict[str, Any]],
    std: list[dict[str, Any]],
    *,
    started: datetime,
    eff_stop: datetime,
    local_tz: tzinfo | None,
    resolve_budget_fn: BudgetResolver,
    is_scarce_fn: Callable[..., bool],
    diverse_checker_fn: Callable[[Mapping[str, Any], Sequence[Mapping[str, Any]]], str | None],
    opts: Mapping[str, Any],
    all_catalog_models: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    mode: str = "calibrate",
    min_samples: int | None = None,
    ignore_proportional_pacing: bool = False,
    max_cost_usd: float = 0.0,
) -> int:
    """Append qualifying discovered candidates into Wave 1/Wave 2 and re-sort deterministically."""
    d_exp, d_std = collect_drain_discovery_candidates(
        engine,
        eligible_models,
        started=started,
        eff_stop=eff_stop,
        local_tz=local_tz,
        resolve_budget_fn=resolve_budget_fn,
        is_scarce_fn=is_scarce_fn,
        diverse_checker_fn=diverse_checker_fn,
        all_catalog_models=all_catalog_models,
        mode=mode,
        min_samples=min_samples,
        ignore_proportional_pacing=ignore_proportional_pacing,
        max_cost_usd=max_cost_usd,
        **opts,
    )
    exp.extend(d_exp)
    std.extend(d_std)
    exp.sort(
        key=lambda r: (
            str(r.get("reset_at_utc") or ""),
            -int(r["remaining_requests"]),
            int(bool(r.get("is_discovered_candidate"))),
        )
    )
    std.sort(
        key=lambda r: (
            -int(r["remaining_requests"]),
            int(bool(r.get("is_discovered_candidate"))),
            str(r["slot_id"]),
            str(r["upstream_model"]),
        )
    )
    return len(d_exp) + len(d_std)


__all__ = [
    "collect_drain_discovery_candidates",
    "diverse_checker_for_slot",
    "is_scarce_quota",
    "merge_discovered_lanes",
    "pick_budget_window",
]
