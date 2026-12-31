"""Autonomous untested-candidate discovery selection for offline drain planning."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any

from adapters.model_check_parts.model_lineage import (
    canonical_provider_key,
    evaluate_slot_pair_diversity,
)
from adapters.quota_engine.catalog import normalize_upstream_model_key
from adapters.quota_engine.clock_resets import (
    format_reset_countdown_local,
    next_window_reset_utc,
    to_iso_utc,
    utc_now,
)
from adapters.quota_engine.engine import UnifiedQuotaEngine

_LONG_POLICIES: frozenset[str] = frozenset({"calendar_midnight_tz", "calendar_month_utc"})


def diverse_checker_for_slot(
    drafter: Mapping[str, Any], pool: Sequence[Mapping[str, Any]]
) -> str | None:
    """Select the first distinct-provider, distinct-family checker in ``pool``."""
    mid = drafter.get("model_id")
    for cand in pool:
        if cand.get("model_id") != mid and not evaluate_slot_pair_diversity(drafter, cand):
            return str(cand["model_id"])
    return None


def pick_budget_window(quota: Any) -> tuple[str, Any, bool] | None:
    """Pick the governing long (or tightest short) quota window for drain budgeting."""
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


def _effective_window_limit(
    engine: UnifiedQuotaEngine | None, quota: Any, scope_type: str, w: Any, now: datetime
) -> int | None:
    if engine is not None:
        raw_lim = engine.refresh_window(quota, scope_type, w, now).get("limit_value")
        if isinstance(raw_lim, int) and not isinstance(raw_lim, bool):
            return raw_lim
    return w.limit


def _is_scarce_window(w: Any, limit: int | None, ceiling: int, now: datetime) -> bool:
    if w.reset_policy not in _LONG_POLICIES or w.metric != "requests" or limit is None:
        return False
    if limit <= 0:
        return True
    if w.reset_policy == "calendar_month_utc":
        reset_dt = next_window_reset_utc("calendar_month_utc", now=now)
        days = max(1.0, (reset_dt - now).total_seconds() / 86400.0) if reset_dt else 1.0
        return (float(limit) / days) <= float(ceiling)
    return limit <= ceiling


def is_scarce_quota(
    quota: Any,
    ceiling: int,
    *,
    current: datetime | None = None,
    engine: UnifiedQuotaEngine | None = None,
) -> bool:
    """Return True when ``quota`` contains a scarce daily or monthly request window."""
    now = utc_now(current)
    scoped = [("account", w) for w in quota.account_windows] + [
        ("model", w) for w in quota.model_windows
    ]
    return any(
        _is_scarce_window(w, _effective_window_limit(engine, quota, sc, w, now), ceiling, now)
        for sc, w in scoped
    )


BudgetResolver = Callable[
    [UnifiedQuotaEngine, Any, datetime], tuple[datetime | None, int, int] | None
]


def _slot_canon_provider(slot: Mapping[str, Any]) -> str:
    ep = str(slot.get("endpoint_url") or "").strip() or None
    return canonical_provider_key(
        str(slot.get("provider") or ""), slot_id=str(slot.get("model_id") or ""), endpoint_url=ep
    )


def _base_slot_by_canonical_provider(
    eligible_models: Sequence[Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]]:
    by_prov: dict[str, Mapping[str, Any]] = {}
    for slot in eligible_models:
        prov = _slot_canon_provider(slot)
        if prov and prov != "local_gpu":
            by_prov.setdefault(prov, slot)
    return by_prov


def _candidate_lane_item(
    engine: UnifiedQuotaEngine,
    base_slot: Mapping[str, Any],
    candidate_upstream: str,
    eligible_models: Sequence[Mapping[str, Any]],
    ctx: Mapping[str, Any],
) -> tuple[str, dict[str, Any]] | None:
    canon_prov = _slot_canon_provider(base_slot)
    quota = engine.catalog.resolve(canon_prov, candidate_upstream)
    started = ctx["started"]
    budget = ctx["resolve_budget_fn"](engine, quota, started) if quota.free_tier_supported else None
    if budget is None:
        return None
    reset_dt, rem, lim = budget
    is_scarce = ctx["is_scarce_fn"](
        quota, engine.catalog.scarcity_policy.scarce_rpd_ceiling, current=started, engine=engine
    )
    if reset_dt is not None and reset_dt < ctx["eff_stop"]:
        bucket = "expiring"
    elif not is_scarce:
        bucket = "standard"
    else:
        return None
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
    rows = mow._read_dossier_rows(db_path)  # noqa: SLF001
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
    cataloged_map: dict[str, set[str]], eligible_models: Sequence[Mapping[str, Any]]
) -> None:
    for slot in eligible_models:
        up = str(slot.get("upstream_model") or "").strip()
        if up and (cp := _slot_canon_provider(slot)):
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
    provider_cache_path: Path | str | None = None,
    watchlist_path: Path | str | None = None,
    explore_state_path: Path | str | None = None,
    analytics_db_path: Path | str | None = None,
    retired_models_path: Path | str | None = None,
    workspace_root: Path | None = None,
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
    cataloged_map, retired_map = collect_cataloged_and_retired(eligible_models, None, ret_p)
    _index_cataloged_by_canonical(cataloged_map, eligible_models)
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
