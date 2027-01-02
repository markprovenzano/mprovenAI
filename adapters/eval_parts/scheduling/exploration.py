"""Rotating provider-discovery and local-runtime exploration scheduling."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.eval_parts.execution.pool_constraints import (
    constrained_exploration_targets,
    constrained_pool_keys_from_catalog,
    is_quota_constrained_slot,
)
from adapters.eval_parts.scheduling.discovery_allocation import (
    AUTO_EXPLORE_SPLIT,
    resolve_exploration_allocation,
)
from adapters.eval_parts.scheduling.exploration_pools import (
    DEFAULT_EXPLORE_ROTATION_STATE_PATH,
    EXPLORE_ROTATION_STATE_ENV,
    ONBOARD_PASS_RATE_FLOOR,
    accounted_and_retired_maps,
    build_exploration_recommendations,
    build_provider_pools,
    catalog_entries,
    classify_model_modality,
    is_chat_capable_model,
    load_modality_eval_harnesses,
    load_non_chat_modality_patterns,
    load_non_chat_model_patterns,
    long_cooling_slot_ids,
    provider_models_from_cache,
    resolve_rotation_state_path,
    sample_round_robin,
)
from adapters.eval_parts.scheduling.explore_state import (
    DEFAULT_EXPLORE_MAX_OUTPUT_TOKENS,
    active_degraded_cooldown_keys,
    active_runtime_exclusion_keys,
    cleared_retired_keys,
    extract_exploration_variant_pairs,
    load_explore_state,
    parse_capacity_split,
    save_explore_state,
)
from adapters.model_check_parts.routing import load_live_quota_state
from adapters.onboarding_parts.model_watchlist import (
    active_watchlist_keys,
    load_model_watchlist,
    resolve_model_watchlist_path,
)
from adapters.onboarding_parts.provider_cache import (
    load_provider_models_cache,
    provider_model_metadata_from_cache,
    resolve_provider_cache_path,
)


def plan_local_exploration_rotation(  # noqa: PLR0913
    loaded_models: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    discovery: Mapping[str, Any],
    *,
    split_spec: str,
    max_candidates: int,
    coverage: Any,
    targeting_mode: str,
) -> dict[str, Any]:
    """Build a strictly local-scoped exploration plan from discovered local runtime tags."""
    by_id = {
        str(e["model_id"]).strip(): e
        for e in catalog_entries(loaded_models)
        if str(e.get("model_id") or "").strip()
    }
    raw_items = [
        item
        for item in (discovery.get("discovered_local_variants") or ())
        if isinstance(item, Mapping)
        and str(item.get("slot_id") or "").strip()
        and str(item.get("upstream_model") or "").strip()
    ]
    if (
        targeting_mode == "coverage"
        and coverage is not None
        and getattr(coverage, "has_history", False)
    ):
        raw_items.sort(
            key=lambda it: (
                coverage.model_sample_count(str(it["slot_id"]), str(it["upstream_model"])),
                str(it["slot_id"]),
                str(it["upstream_model"]),
            )
        )
    limit = max(1, int(max_candidates))
    picks: list[dict[str, str]] = []
    for item in raw_items[:limit]:
        sid, up = str(item["slot_id"]).strip(), str(item["upstream_model"]).strip()
        prov = str(by_id.get(sid, {}).get("provider") or "local_gpu").strip()
        picks.append({"slot_id": sid, "provider": prov, "upstream_model": up, "tier": "explore"})
    return {
        "enabled": True,
        "scope": "local",
        "split": split_spec,
        "allocation_mode": "local_discovered_only",
        "discovery_share": 1.0 if picks else 0.0,
        "untested_discovered_ratio": 1.0 if picks else 0.0,
        "zero_sample_targets": len(picks),
        "benched_proven_items": 0,
        "budget_allocation": {
            "established": len(discovery.get("selected_slots") or ()),
            "explore": len(picks),
            "recovery": 0,
        },
        "explore_variants": picks,
        "recovery_variants": [],
        "max_per_provider": None,
        "constrained_providers": [],
        "constrained_pool_keys": [],
        "constrained_pool_concurrency_cap": None,
        "max_output_tokens_cap": DEFAULT_EXPLORE_MAX_OUTPUT_TOKENS,
        "provider_cursor": 0,
        "skipped_cooling_providers": [],
        "skipped_degraded_models": [],
        "skipped_retired_models": [],
        "skipped_by_modality": {},
        "providers_sampled": sorted({p["provider"] for p in picks}),
        "cache_path": None,
        "rotation_state_path": None,
        "catalogs_mutated": False,
    }


DEFAULT_EXPLORE_SPLIT = AUTO_EXPLORE_SPLIT

DEFAULT_EXPLORE_MAX_CANDIDATES = 4


def _partition_open_providers(
    ready_cloud_slots: Sequence[str],
    by_id: Mapping[str, Mapping[str, Any]],
    cooled: set[str],
) -> tuple[dict[str, str], list[str]]:
    cooling_provs: set[str] = set()
    for sid in ready_cloud_slots:
        entry = by_id.get(sid)
        prov = str(entry.get("provider") or "").strip() if isinstance(entry, Mapping) else ""
        if prov and sid in cooled:
            cooling_provs.add(prov)
    base_slot_by_prov: dict[str, str] = {}
    for sid in ready_cloud_slots:
        entry = by_id.get(sid)
        prov = str(entry.get("provider") or "").strip() if isinstance(entry, Mapping) else ""
        if prov and prov not in cooling_provs:
            base_slot_by_prov.setdefault(prov, sid)
    return base_slot_by_prov, sorted(cooling_provs)


def _sorted_modality_skips(raw: Mapping[str, list[str]]) -> dict[str, list[str]]:
    return {mod: sorted(items) for mod, items in sorted(raw.items()) if items}


def _persist_rotation_cursors(
    state_path: Path | None,
    explore_state: dict[str, Any],
    cursors: dict[str, int],
    provider_cursor: int,
    explore_picks: Sequence[Mapping[str, Any]],
) -> None:
    if explore_picks:
        explore_state.update({"cursors": cursors, "provider_cursor": provider_cursor})
        save_explore_state(state_path, explore_state)


def plan_exploration_rotation(  # noqa: PLR0913
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    ready_cloud_slots: Sequence[str],
    *,
    established_count: int = 1,
    split_spec: str = DEFAULT_EXPLORE_SPLIT,
    max_candidates: int = DEFAULT_EXPLORE_MAX_CANDIDATES,
    max_per_provider: int | None = None,
    max_iterations: int | None = None,
    workspace_root: Path | None = None,
    provider_cache_path: Path | str | None = None,
    explore_state_path: Path | str | None = None,
    quota_state: Mapping[str, Any] | None = None,
    quota_state_path: Path | None = None,
    quota_governor: Any = None,
    cooldown_skip_threshold_seconds: float | None = None,
    resolved_backends: Mapping[str, str] | None = None,
    watchlist_path: Path | str | None = None,
    active_modality_harnesses: Sequence[str] | set[str] | frozenset[str] | None = None,
    cleared_retired_models: Sequence[str] | None = None,
    now: float | None = None,
    coverage: Any = None,
    targeting_mode: str = "uniform",
    established_slots: Sequence[str] = (),
    slot_upstreams: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Select bounded rotating exploration and cleared-only recovery candidates."""
    root = workspace_root or Path(".")
    entries = catalog_entries(models_catalog)
    by_id = {str(e["model_id"]).strip(): e for e in entries if str(e.get("model_id") or "").strip()}
    accounted_by_prov, retired_by_prov = accounted_and_retired_maps(entries, root)
    live_quota: Mapping[str, Any] = (
        quota_state
        if isinstance(quota_state, Mapping)
        else (load_live_quota_state(quota_state_path) or {})
    )
    moment = time.time() if now is None else float(now)
    cooled = long_cooling_slot_ids(
        live_quota,
        entries,
        moment,
        skip_threshold_seconds=cooldown_skip_threshold_seconds,
        resolved_backends=resolved_backends,
        governor=quota_governor,
    )
    base_slot_by_prov, skipped_cooling = _partition_open_providers(ready_cloud_slots, by_id, cooled)
    cache_path = resolve_provider_cache_path(provider_cache_path, workspace_root=root)
    cache_doc = load_provider_models_cache(cache_path)
    cached_by_prov = provider_models_from_cache(cache_doc)
    cached_meta_by_prov = provider_model_metadata_from_cache(cache_doc)
    state_path = resolve_rotation_state_path(explore_state_path, workspace_root=root)
    explore_state = load_explore_state(state_path)
    wl_path = resolve_model_watchlist_path(watchlist_path, workspace_root=root)
    watchlist_blocked = active_watchlist_keys(
        load_model_watchlist(wl_path), now=moment, exclude_due=True
    )
    runtime_excluded = active_runtime_exclusion_keys(explore_state)
    degraded_keys = (
        active_degraded_cooldown_keys(explore_state, now=moment)
        | watchlist_blocked
        | runtime_excluded
    )
    cleared_retired = cleared_retired_keys(explore_state, cleared_retired_models)
    skipped_by_modality: dict[str, list[str]] = {}
    skipped_retired: list[str] = []
    explore_pools, recovery_pools = build_provider_pools(
        base_slot_by_prov,
        cached_by_prov,
        accounted_by_prov,
        retired_by_prov,
        provider_model_metadata=cached_meta_by_prov,
        degraded_keys=degraded_keys,
        cleared_retired_keys=cleared_retired,
        non_chat_patterns=load_non_chat_model_patterns(root / "catalogs"),
        modality_patterns=load_non_chat_modality_patterns(root / "catalogs"),
        modality_harnesses=load_modality_eval_harnesses(root / "catalogs"),
        active_harnesses=active_modality_harnesses,
        skipped_by_modality=skipped_by_modality,
        skipped_retired=skipped_retired,
    )
    explore_pools, est_cap, exp_cap, rec_cap, split_label, alloc_meta = (
        resolve_exploration_allocation(
            split_spec=split_spec,
            explore_pools=explore_pools,
            recovery_pools=recovery_pools,
            base_slot_by_prov=base_slot_by_prov,
            established_slots=established_slots or list(ready_cloud_slots),
            slot_upstreams=slot_upstreams or {},
            coverage=coverage,
            targeting_mode=targeting_mode,
            established_count=established_count,
            max_candidates=max_candidates,
            max_iterations=max_iterations,
        )
    )
    cursors = dict(explore_state.get("cursors") or {})
    provider_cursor_box = {"provider_cursor": int(explore_state.get("provider_cursor") or 0)}
    constrained_providers, constrained_pool_keys, constrained_caps = (
        constrained_exploration_targets(base_slot_by_prov, by_id, live_quota)
    )
    explore_picks = sample_round_robin(
        explore_pools,
        base_slot_by_prov,
        cursors,
        exp_cap,
        "explore",
        max_per_provider=max_per_provider,
        per_provider_caps=constrained_caps,
        provider_cursor_state=provider_cursor_box,
    )
    recovery_picks = sample_round_robin(
        recovery_pools,
        base_slot_by_prov,
        {},
        rec_cap,
        "recovery",
        max_per_provider=max_per_provider,
        per_provider_caps=constrained_caps,
    )
    _persist_rotation_cursors(
        state_path, explore_state, cursors, provider_cursor_box["provider_cursor"], explore_picks
    )
    return {
        "enabled": True,
        "split": split_label,
        "allocation_mode": alloc_meta["allocation_mode"],
        "discovery_share": alloc_meta["discovery_share"],
        "untested_discovered_ratio": alloc_meta["untested_discovered_ratio"],
        "zero_sample_targets": alloc_meta["zero_sample_targets"],
        "benched_proven_items": alloc_meta["benched_proven_items"],
        "budget_allocation": {"established": est_cap, "explore": exp_cap, "recovery": rec_cap},
        "explore_variants": explore_picks,
        "recovery_variants": recovery_picks,
        "max_per_provider": max_per_provider,
        "constrained_providers": constrained_providers,
        "constrained_pool_keys": constrained_pool_keys,
        "constrained_pool_concurrency_cap": (
            min(constrained_caps.values()) if constrained_caps else None
        ),
        "max_output_tokens_cap": DEFAULT_EXPLORE_MAX_OUTPUT_TOKENS,
        "provider_cursor": provider_cursor_box["provider_cursor"],
        "skipped_cooling_providers": skipped_cooling,
        "skipped_degraded_models": sorted(f"{p}|{m}" for p, m in degraded_keys),
        "skipped_retired_models": sorted(dict.fromkeys(skipped_retired)),
        "skipped_by_modality": _sorted_modality_skips(skipped_by_modality),
        "providers_sampled": sorted({p["provider"] for p in (*explore_picks, *recovery_picks)}),
        "cache_path": cache_path.as_posix() if cache_path is not None else None,
        "rotation_state_path": state_path.as_posix() if state_path is not None else None,
        "catalogs_mutated": False,
    }


def merge_exploration_targets(  # noqa: PLR0913
    loaded_models: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    discovery: Mapping[str, Any],
    variant_specs: Sequence[tuple[str, str]],
    max_iterations: int | None,
    *,
    explore_discovered: bool,
    explore_split: str,
    explore_max_candidates: int,
    explore_max_per_provider: int | None = None,
    provider_cache_path: Path | str | None,
    explore_state_path: Path | str | None,
    quota_state: Mapping[str, Any] | None,
    quota_state_path: Path | None,
    cleared_retired_models: Sequence[str] | None = None,
    coverage: Any = None,
    targeting_mode: str = "uniform",
) -> tuple[dict[str, Any] | None, list[tuple[str, str]], bool]:
    """Append bounded rotating exploration/recovery variants honoring ``discovery['scope']``."""
    combined = list(variant_specs)
    if not explore_discovered:
        return None, combined, False
    if str(discovery.get("scope") or "all").strip().lower() == "local":
        plan = plan_local_exploration_rotation(
            loaded_models,
            discovery,
            split_spec=explore_split,
            max_candidates=int(explore_max_candidates),
            coverage=coverage,
            targeting_mode=targeting_mode,
        )
        for item in plan["explore_variants"]:
            pair = (str(item["slot_id"]), str(item["upstream_model"]))
            if pair not in combined:
                combined.append(pair)
        return plan, combined, not variant_specs
    plan = plan_exploration_rotation(
        loaded_models,
        discovery["all_ready_cloud_slots"],
        established_count=len(discovery["selected_slots"]),
        split_spec=explore_split,
        max_candidates=int(explore_max_candidates),
        max_per_provider=explore_max_per_provider,
        max_iterations=max_iterations,
        provider_cache_path=provider_cache_path,
        explore_state_path=explore_state_path,
        quota_state=quota_state,
        quota_state_path=quota_state_path,
        resolved_backends=discovery.get("resolved_backends"),
        cleared_retired_models=cleared_retired_models,
        coverage=coverage,
        targeting_mode=targeting_mode,
        established_slots=discovery.get("selected_slots") or (),
        slot_upstreams=discovery.get("slot_upstream_models") or {},
    )
    for key in ("explore_variants", "recovery_variants"):
        for item in plan.get(key) or ():
            pair = (str(item["slot_id"]), str(item["upstream_model"]))
            if pair not in combined:
                combined.append(pair)
    return plan, combined, not variant_specs


def clamped_explore_max_tokens(
    slot_id: str,
    models_catalog: Any,
    ceiling: int = DEFAULT_EXPLORE_MAX_OUTPUT_TOKENS,
) -> int:
    """Return ``min(slot.max_output_tokens, ceiling)`` for exploratory unknown-model variants."""
    for entry in catalog_entries(models_catalog):
        if str(entry.get("model_id") or "").strip() == slot_id:
            slot_cap = entry.get("max_output_tokens")
            if isinstance(slot_cap, int) and not isinstance(slot_cap, bool) and slot_cap > 0:
                return min(slot_cap, ceiling)
            break
    return ceiling


__all__ = [
    "DEFAULT_EXPLORE_MAX_CANDIDATES",
    "DEFAULT_EXPLORE_MAX_OUTPUT_TOKENS",
    "DEFAULT_EXPLORE_ROTATION_STATE_PATH",
    "DEFAULT_EXPLORE_SPLIT",
    "EXPLORE_ROTATION_STATE_ENV",
    "ONBOARD_PASS_RATE_FLOOR",
    "build_exploration_recommendations",
    "clamped_explore_max_tokens",
    "classify_model_modality",
    "constrained_pool_keys_from_catalog",
    "extract_exploration_variant_pairs",
    "is_chat_capable_model",
    "is_quota_constrained_slot",
    "load_non_chat_modality_patterns",
    "load_non_chat_model_patterns",
    "merge_exploration_targets",
    "parse_capacity_split",
    "plan_exploration_rotation",
    "plan_local_exploration_rotation",
]
