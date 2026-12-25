"""Bounded rotating candidate exploration from the 24h cloud provider discovery cache."""

from __future__ import annotations

import math
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.model_check_parts.routing_signals import cooled_slot_ids, load_live_quota_state
from adapters.onboarding_parts.provider_cache import (
    load_provider_models_cache,
    resolve_provider_cache_path,
)

from .exploration_pools import (
    DEFAULT_EXPLORE_ROTATION_STATE_PATH,
    EXPLORE_ROTATION_STATE_ENV,
    accounted_and_retired_maps,
    build_provider_pools,
    catalog_entries,
    classify_model_modality,
    is_chat_capable_model,
    load_non_chat_modality_patterns,
    load_non_chat_model_patterns,
    provider_models_from_cache,
    resolve_rotation_state_path,
    sample_round_robin,
)
from .explore_state import (
    DEFAULT_EXPLORE_MAX_OUTPUT_TOKENS,
    active_degraded_cooldown_keys,
    cleared_retired_keys,
    extract_exploration_variant_pairs,
    load_explore_state,
    parse_capacity_split,
    save_explore_state,
)
from .pool_constraints import (
    CONSTRAINED_POOL_DISCOVERY_CONCURRENCY,
    constrained_exploration_targets,
    constrained_pool_keys_from_catalog,
    is_quota_constrained_slot,
)

DEFAULT_EXPLORE_SPLIT = "80/15/5"
DEFAULT_EXPLORE_MAX_CANDIDATES = 4
ONBOARD_PASS_RATE_FLOOR = 0.85
_SPLIT_PERCENT_TOTAL = 100


def _compute_capacity_caps(
    *,
    established_count: int,
    split: tuple[int, int, int],
    max_candidates: int,
    max_iterations: int | None,
) -> tuple[int, int, int]:
    est_pct, exp_pct, rec_pct = split
    cap = max(1, int(max_candidates))
    if max_iterations is not None and max_iterations > 0:
        est_cap = max(1, math.floor(max_iterations * est_pct / _SPLIT_PERCENT_TOTAL))
        exp_raw = math.floor(max_iterations * exp_pct / _SPLIT_PERCENT_TOTAL)
        rec_raw = math.floor(max_iterations * rec_pct / _SPLIT_PERCENT_TOTAL)
        exp_cap = min(cap, max(1 if exp_pct > 0 else 0, exp_raw))
        rec_cap = min(cap, max(1 if rec_pct > 0 else 0, rec_raw))
        return min(established_count, est_cap), exp_cap, rec_cap
    base_total = max(established_count, 1)
    exp_cap = min(cap, max(1 if exp_pct > 0 else 0, round(base_total * exp_pct / max(1, est_pct))))
    rec_cap = min(cap, max(1 if rec_pct > 0 else 0, round(base_total * rec_pct / max(1, est_pct))))
    return established_count, exp_cap, rec_cap


def _partition_open_providers(
    ready_cloud_slots: Sequence[str],
    by_id: Mapping[str, Mapping[str, Any]],
    cooled: set[str],
) -> tuple[dict[str, str], list[str]]:
    base_slot_by_prov: dict[str, str] = {}
    skipped_cooling: list[str] = []
    for sid in ready_cloud_slots:
        entry = by_id.get(sid)
        prov = str(entry.get("provider") or "").strip() if isinstance(entry, Mapping) else ""
        if not prov:
            continue
        if sid in cooled:
            if prov not in skipped_cooling:
                skipped_cooling.append(prov)
        else:
            base_slot_by_prov.setdefault(prov, sid)
    return base_slot_by_prov, sorted(skipped_cooling)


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
    cleared_retired_models: Sequence[str] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Select bounded rotating exploration and cleared-only recovery candidates."""
    root, split = workspace_root or Path("."), parse_capacity_split(split_spec)
    entries = catalog_entries(models_catalog)
    by_id = {str(e["model_id"]).strip(): e for e in entries if str(e.get("model_id") or "").strip()}
    accounted_by_prov, retired_by_prov = accounted_and_retired_maps(entries, root)
    live_quota: Mapping[str, Any] = (
        quota_state
        if isinstance(quota_state, Mapping)
        else (load_live_quota_state(quota_state_path) or {})
    )
    moment = time.time() if now is None else float(now)
    cooled = cooled_slot_ids(live_quota, entries, moment)
    base_slot_by_prov, skipped_cooling = _partition_open_providers(ready_cloud_slots, by_id, cooled)
    cache_path = resolve_provider_cache_path(provider_cache_path, workspace_root=root)
    cached_by_prov = provider_models_from_cache(load_provider_models_cache(cache_path))
    state_path = resolve_rotation_state_path(explore_state_path, workspace_root=root)
    explore_state = load_explore_state(state_path)
    degraded_keys = active_degraded_cooldown_keys(explore_state, now=moment)
    cleared_retired = cleared_retired_keys(explore_state, cleared_retired_models)
    skipped_by_modality: dict[str, list[str]] = {}
    skipped_retired: list[str] = []
    explore_pools, recovery_pools = build_provider_pools(
        base_slot_by_prov,
        cached_by_prov,
        accounted_by_prov,
        retired_by_prov,
        degraded_keys=degraded_keys,
        cleared_retired_keys=cleared_retired,
        non_chat_patterns=load_non_chat_model_patterns(root / "catalogs"),
        modality_patterns=load_non_chat_modality_patterns(root / "catalogs"),
        skipped_by_modality=skipped_by_modality,
        skipped_retired=skipped_retired,
    )
    est_cap, exp_cap, rec_cap = _compute_capacity_caps(
        established_count=established_count,
        split=split,
        max_candidates=max_candidates,
        max_iterations=max_iterations,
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
        "split": f"{split[0]}/{split[1]}/{split[2]}",
        "budget_allocation": {"established": est_cap, "explore": exp_cap, "recovery": rec_cap},
        "explore_variants": explore_picks,
        "recovery_variants": recovery_picks,
        "max_per_provider": max_per_provider,
        "constrained_providers": constrained_providers,
        "constrained_pool_keys": constrained_pool_keys,
        "constrained_pool_concurrency_cap": CONSTRAINED_POOL_DISCOVERY_CONCURRENCY,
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


def _index_exploration_tiers(
    exploration_plan: Mapping[str, Any],
) -> dict[tuple[str, str], tuple[str, str]]:
    return {
        (str(item.get("slot_id") or ""), str(item.get("upstream_model") or "")): (
            str(item.get("tier") or "explore"),
            str(item.get("provider") or ""),
        )
        for key in ("explore_variants", "recovery_variants")
        for item in exploration_plan.get(key) or ()
        if isinstance(item, Mapping)
    }


def _format_candidate_rec(pair: tuple[str, str], tier: str, prov: str, rate: float) -> str:
    label = f"{pair[0]}[{pair[1]}]"
    if tier == "recovery":
        return (
            f"[RECOVERY_READY] {label} ({prov}): {rate:.0%} pass — candidate for "
            "human-approved PR reactivation (catalogs unchanged)."
        )
    return (
        f"[ONBOARD_CANDIDATE] {label} ({prov}): {rate:.0%} pass — candidate for "
        "human-approved PR onboarding into catalogs/models/."
    )


def _run_passed(run: Mapping[str, Any]) -> bool:
    if "benchmark_passed" in run:
        return bool(run.get("benchmark_passed"))
    return run.get("status") == "ok" and run.get("agreement_status") == "agreed"


def build_exploration_recommendations(
    runs: Sequence[Mapping[str, Any]], exploration_plan: Mapping[str, Any] | None
) -> list[str]:
    """Emit redacted scoreboard onboarding/recovery recommendations with zero catalog mutation."""
    if not isinstance(exploration_plan, Mapping) or not exploration_plan.get("enabled"):
        return []
    tier_by_pair = _index_exploration_tiers(exploration_plan)
    grouped: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for run in runs:
        pair = (str(run.get("base_slot_id") or ""), str(run.get("upstream_model_override") or ""))
        if pair in tier_by_pair:
            grouped.setdefault(pair, []).append(run)
    recs: list[str] = []
    for pair, items in sorted(grouped.items()):
        rate = sum(int(_run_passed(r)) for r in items) / len(items) if items else 0.0
        if rate >= ONBOARD_PASS_RATE_FLOOR:
            tier, prov = tier_by_pair[pair]
            recs.append(_format_candidate_rec(pair, tier, prov, rate))
    return recs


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
) -> tuple[dict[str, Any] | None, list[tuple[str, str]], bool]:
    """Append bounded rotating exploration/recovery variants when ``explore_discovered`` is set."""
    combined = list(variant_specs)
    if not explore_discovered:
        return None, combined, False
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
        cleared_retired_models=cleared_retired_models,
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
    "CONSTRAINED_POOL_DISCOVERY_CONCURRENCY",
    "DEFAULT_EXPLORE_MAX_CANDIDATES",
    "DEFAULT_EXPLORE_MAX_OUTPUT_TOKENS",
    "DEFAULT_EXPLORE_ROTATION_STATE_PATH",
    "DEFAULT_EXPLORE_SPLIT",
    "EXPLORE_ROTATION_STATE_ENV",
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
]
