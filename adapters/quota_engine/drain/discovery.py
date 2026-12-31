"""Autonomous untested-candidate discovery selection for offline drain planning."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any

from adapters.model_check_parts.model_lineage import canonical_provider_key
from adapters.quota_engine.catalog import normalize_upstream_model_key
from adapters.quota_engine.clock_resets import format_reset_countdown_local, to_iso_utc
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


def _base_slot_by_canonical_provider(
    eligible_models: Sequence[Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]]:
    by_prov: dict[str, Mapping[str, Any]] = {}
    for slot in eligible_models:
        prov = slot_canonical_provider(slot)
        if prov and prov != "local_gpu":
            by_prov.setdefault(prov, slot)
    return by_prov


def _all_catalog_entries(
    eligible_models: Sequence[Mapping[str, Any]],
    all_catalog_models: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> list[Mapping[str, Any]]:
    """Combine full catalog entries (including paused slots) with eligible drain slots."""
    raw = (
        all_catalog_models.get("models", [])
        if isinstance(all_catalog_models, Mapping)
        else (all_catalog_models or ())
    )
    entries = (
        [m for m in raw if isinstance(m, Mapping)]
        if isinstance(raw, Sequence) and not isinstance(raw, str | bytes)
        else []
    )
    return [*entries, *eligible_models] if entries else list(eligible_models)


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
        f"{quota.provider_id}:{quota.upstream_model}"
        if quota.limit_scope == "per_model"
        else quota.provider_id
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


def _load_funnel_excluded_warehouse_keys(
    root: Path, *, analytics_db_path: Path | str | None = None
) -> set[tuple[str, str]]:
    """Exclude fully sampled or zero-pass warehouse models while admitting partial passes."""
    from adapters.onboarding_parts import model_onboard_warehouse as mow  # noqa: PLC0415
    from adapters.onboarding_parts.model_onboard_exclusions import (  # noqa: PLC0415
        aggregate_dossier_rows,
    )

    db_path = mow.resolve_onboard_warehouse_path(root, analytics_db_path)
    if db_path is None:
        return set()
    min_samples, _ = mow.resolve_warehouse_graduation_floors(root)
    rows = mow.read_warehouse_dossier_rows(db_path)
    excluded: set[tuple[str, str]] = {
        (str(it["provider"]).strip().lower(), normalize_upstream_model_key(it["upstream_model"]))
        for it in aggregate_dossier_rows(rows)
        if (cnt := int(it.get("sample_count") or 0)) > 0
        and (cnt >= min_samples or float(it.get("weighted_pass") or 0.0) <= 0.0)
    }
    for row in rows:
        pl = str(row.get("provider") or "").strip().lower()
        uk = normalize_upstream_model_key(str(row.get("upstream_model") or ""))
        canon = canonical_provider_key(pl, slot_id=str(row.get("slot_id") or "") or None) or pl
        if pl and (canon, uk) in excluded:
            excluded.add((pl, uk))
    return excluded


def _index_cataloged_by_canonical(
    cataloged_map: dict[str, set[str]], catalog_entries: Sequence[Mapping[str, Any]]
) -> None:
    for slot in catalog_entries:
        up = str(slot.get("upstream_model") or "").strip()
        if up and (cp := slot_canonical_provider(slot)):
            cataloged_map.setdefault(cp, set()).add(normalize_upstream_model_key(up))


def _expand_cataloged_aliases(
    engine: UnifiedQuotaEngine, canon_prov: str, cat_set: set[str]
) -> set[str]:
    """Expand cataloged upstream IDs with canonical IDs and aliases from provider_quotas.json."""
    expanded = {normalize_upstream_model_key(m) for m in cat_set if str(m).strip()}
    spec = engine.catalog.get_provider(canon_prov)
    if spec is None or not expanded:
        return expanded
    for ovr in spec.model_overrides:
        keys = {
            normalize_upstream_model_key(ovr.upstream_model),
            *(normalize_upstream_model_key(a) for a in ovr.aliases),
        }
        if keys & expanded:
            expanded.update(keys)
    return expanded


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
    raw_disc = entry.get("discovered_models")
    discovered = (
        [str(m).strip() for m in raw_disc if str(m).strip()] if isinstance(raw_disc, list) else []
    )
    raw_meta = entry.get("discovered_model_metadata")
    meta_map = raw_meta if isinstance(raw_meta, Mapping) else {}
    raw_cat = ctx["cataloged_map"].get(raw_prov, set()) | ctx["cataloged_map"].get(
        canon_prov, set()
    )
    cat_set = _expand_cataloged_aliases(engine, canon_prov, raw_cat)
    ret_set = ctx["retired_map"].get(raw_prov, set()) | ctx["retired_map"].get(canon_prov, set())
    buckets = ctx["partition_fn"](
        raw_prov,
        discovered,
        meta_map,
        cataloged=cat_set,
        retired=ret_set,
        watchlisted_or_excluded=ctx["wl_excl"],
        evaluated=ctx["evaluated"],
        catalogs_dir=ctx["cat_dir"],
    )
    expiring: list[dict[str, Any]] = []
    standard: list[dict[str, Any]] = []
    for cand in buckets["untested_chat_candidates"]:
        dedup_key = (canon_prov, engine.catalog.resolve(canon_prov, cand).upstream_model)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        built = _candidate_lane_item(engine, base_slot, cand, eligible_models, ctx)
        if built is not None:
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
        "min_samples": (
            int(min_samples) if min_samples is not None else load_bootstrap_sample_floor(root)
        ),
        "ignore_proportional_pacing": bool(ignore_proportional_pacing),
    }
    expiring: list[dict[str, Any]] = []
    standard: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for raw_key, entry in sorted(providers_map.items()):
        if not isinstance(entry, Mapping) or not entry.get("reachable"):
            continue
        raw_prov = str(entry.get("provider") or "").strip() or str(raw_key).split("|", 1)[0].strip()
        ep = str(entry.get("endpoint_url") or "").strip() or None
        canon_prov = canonical_provider_key(raw_prov, endpoint_url=ep)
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
