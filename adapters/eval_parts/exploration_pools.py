"""Provider cache filtering, rotation cursor I/O, and round-robin sampling for exploration."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.eval_parts.explore_state import (
    DEFAULT_EXPLORE_STATE_PATH,
    EXPLORE_STATE_ENV,
    load_explore_state,
    resolve_explore_state_path,
    save_explore_state,
)
from adapters.eval_parts.modality import (
    classify_model_modality,
    is_chat_capable_model,  # noqa: F401
    load_non_chat_modality_patterns,
    load_non_chat_model_patterns,
)
from adapters.onboarding_parts.provider_cache import norm_model_key, read_retired_by_provider

DEFAULT_EXPLORE_ROTATION_STATE_PATH = DEFAULT_EXPLORE_STATE_PATH
EXPLORE_ROTATION_STATE_ENV = EXPLORE_STATE_ENV


def resolve_rotation_state_path(
    state_path: Path | str | None, workspace_root: Path | None = None
) -> Path | None:
    """Resolve the persistent exploration rotation and cooldown path outside ``catalogs/``."""
    return resolve_explore_state_path(state_path, workspace_root=workspace_root)


def load_rotation_cursors(path: Path | None) -> dict[str, int]:
    """Load persisted per-provider exploration cursors."""
    return dict(load_explore_state(path).get("cursors") or {})


def save_rotation_cursors(path: Path | None, cursors: Mapping[str, int]) -> None:
    """Atomically write redacted per-provider rotation cursors outside ``catalogs/``."""
    if path is None:
        return
    existing = load_explore_state(path)
    existing["cursors"] = dict(cursors)
    save_explore_state(path, existing)


def catalog_entries(
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Normalize a models catalog mapping or list into plain dicts."""
    raw = (
        models_catalog.get("models", [])
        if isinstance(models_catalog, Mapping)
        else list(models_catalog)
    )
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [dict(item) for item in raw if isinstance(item, Mapping)]


def accounted_and_retired_maps(
    entries: Sequence[Mapping[str, Any]], workspace_root: Path
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Collect normalized accounted and retired upstream IDs keyed by provider."""
    retired = read_retired_by_provider(workspace_root / "catalogs" / "models_retired.json")
    accounted: dict[str, set[str]] = {p: set(ids) for p, ids in retired.items()}
    for entry in entries:
        prov = str(entry.get("provider") or "").strip()
        up = str(entry.get("upstream_model") or "").strip()
        if prov and up:
            accounted.setdefault(prov, set()).add(norm_model_key(up))
    return accounted, retired


def provider_models_from_cache(cache_doc: Mapping[str, Any]) -> dict[str, list[str]]:
    """Extract deduplicated reachable upstream model lists grouped by provider."""
    providers = cache_doc.get("providers")
    if not isinstance(providers, Mapping):
        return {}
    grouped: dict[str, list[str]] = {}
    for raw_key, entry in sorted(providers.items()):
        if not isinstance(entry, Mapping) or not entry.get("reachable"):
            continue
        prov = str(entry.get("provider") or "").strip() or str(raw_key).split("|", 1)[0].strip()
        models = entry.get("discovered_models")
        if prov and isinstance(models, list):
            bucket = grouped.setdefault(prov, [])
            for item in models:
                mid = str(item).strip()
                if mid and mid not in bucket:
                    bucket.append(mid)
    return grouped


def _collect_chat_eligible(  # noqa: PLR0913
    discovered: Sequence[str],
    *,
    prov: str,
    blocked: set[tuple[str, str]],
    active_patterns: tuple[str, ...],
    modality_patterns: Mapping[str, str],
    skipped_by_modality: dict[str, list[str]] | None,
) -> list[str]:
    prov_l = prov.strip().lower()
    eligible: list[str] = []
    for mid in discovered:
        modality = classify_model_modality(
            mid, prov, modality_patterns=modality_patterns, patterns=active_patterns
        )
        if modality != "chat":
            if skipped_by_modality is not None:
                skipped_by_modality.setdefault(modality, []).append(f"{prov}|{mid}")
            continue
        if (prov_l, mid.strip().lower()) not in blocked:
            eligible.append(mid)
    return eligible


def _filter_provider_candidates(  # noqa: PLR0913
    discovered: Sequence[str],
    *,
    prov: str,
    acct: set[str],
    ret_set: set[str],
    blocked: set[tuple[str, str]],
    active_patterns: tuple[str, ...],
    modality_patterns: Mapping[str, str],
    skipped_by_modality: dict[str, list[str]] | None,
) -> tuple[list[str], list[str]]:
    eligible = _collect_chat_eligible(
        discovered,
        prov=prov,
        blocked=blocked,
        active_patterns=active_patterns,
        modality_patterns=modality_patterns,
        skipped_by_modality=skipped_by_modality,
    )
    unaccounted = [mid for mid in eligible if norm_model_key(mid) not in acct]
    if prov.strip().lower() == "openrouter":
        unaccounted = [mid for mid in unaccounted if ":free" in mid.lower()] or unaccounted
    return unaccounted, [mid for mid in eligible if norm_model_key(mid) in ret_set]


def build_provider_pools(  # noqa: PLR0913
    base_slot_by_prov: Mapping[str, str],
    cached_by_prov: Mapping[str, list[str]],
    accounted_by_prov: Mapping[str, set[str]],
    retired_by_prov: Mapping[str, set[str]],
    *,
    degraded_keys: set[tuple[str, str]] | None = None,
    non_chat_patterns: Sequence[str] | None = None,
    modality_patterns: Mapping[str, str] | None = None,
    skipped_by_modality: dict[str, list[str]] | None = None,
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Build per-provider chat-capable explore and recovery pools with modality attribution."""
    explore_pools: dict[str, list[str]] = {}
    recovery_pools: dict[str, list[str]] = {}
    blocked = degraded_keys or set()
    active_patterns = (
        tuple(non_chat_patterns)
        if non_chat_patterns is not None
        else load_non_chat_model_patterns()
    )
    active_modalities = (
        dict(modality_patterns)
        if modality_patterns is not None
        else load_non_chat_modality_patterns()
    )
    for prov in sorted(base_slot_by_prov):
        if not (discovered := cached_by_prov.get(prov, [])):
            continue
        explore_pools[prov], recovery_pools[prov] = _filter_provider_candidates(
            discovered,
            prov=prov,
            acct=accounted_by_prov.get(prov, set()),
            ret_set=retired_by_prov.get(prov, set()),
            blocked=blocked,
            active_patterns=active_patterns,
            modality_patterns=active_modalities,
            skipped_by_modality=skipped_by_modality,
        )
    return explore_pools, recovery_pools


def _positive_optional_int(value: int | None) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return max(1, value)
    return None


def _advance_provider_cursors(
    pools_by_provider: Mapping[str, list[str]],
    cursors: dict[str, int],
    offsets: Mapping[str, int],
) -> None:
    for prov, used in offsets.items():
        if used > 0 and pools_by_provider[prov]:
            cursors[prov] = (cursors.get(prov, 0) + used) % len(pools_by_provider[prov])


def _sample_one_round(  # noqa: PLR0913, PLR0917
    active: list[str],
    pools_by_provider: Mapping[str, list[str]],
    base_slot_by_provider: Mapping[str, str],
    cursors: Mapping[str, int],
    offsets: dict[str, int],
    selected: list[dict[str, str]],
    *,
    limit: int,
    tier: str,
    per_prov_cap: int | None,
) -> list[str]:
    next_active: list[str] = []
    for prov in active:
        if len(selected) >= limit:
            next_active.append(prov)
            continue
        pool = pools_by_provider[prov]
        idx = (cursors.get(prov, 0) + offsets[prov]) % len(pool)
        offsets[prov] += 1
        selected.append(
            {
                "slot_id": base_slot_by_provider[prov],
                "provider": prov,
                "upstream_model": pool[idx],
                "tier": tier,
            }
        )
        if offsets[prov] < len(pool) and (per_prov_cap is None or offsets[prov] < per_prov_cap):
            next_active.append(prov)
    return next_active


def sample_round_robin(  # noqa: PLR0913
    pools_by_provider: Mapping[str, list[str]],
    base_slot_by_provider: Mapping[str, str],
    cursors: dict[str, int],
    limit: int,
    tier: str,
    *,
    max_per_provider: int | None = None,
    provider_cursor_state: dict[str, int] | None = None,
) -> list[dict[str, str]]:
    """Sample up to ``limit`` candidates rotating fairly across providers and model cursors."""
    selected: list[dict[str, str]] = []
    base_active = [p for p in sorted(pools_by_provider) if pools_by_provider[p]]
    if limit <= 0 or not base_active:
        return selected
    per_prov_cap = _positive_optional_int(max_per_provider)
    start_idx = (
        int(provider_cursor_state.get("provider_cursor", 0)) % len(base_active)
        if isinstance(provider_cursor_state, dict)
        else 0
    )
    active = [*base_active[start_idx:], *base_active[:start_idx]]
    offsets = dict.fromkeys(active, 0)
    while len(selected) < limit and active:
        active = _sample_one_round(
            active,
            pools_by_provider,
            base_slot_by_provider,
            cursors,
            offsets,
            selected,
            limit=limit,
            tier=tier,
            per_prov_cap=per_prov_cap,
        )
    _advance_provider_cursors(pools_by_provider, cursors, offsets)
    if isinstance(provider_cursor_state, dict) and selected:
        sampled_provs = sum(1 for count in offsets.values() if count > 0)
        provider_cursor_state["provider_cursor"] = (start_idx + sampled_provs) % len(base_active)
    return selected


def add_eval_exploration_args(
    parser: Any, *, default_split: str, default_max_candidates: int
) -> None:
    """Register rotating provider-discovery exploration flags on an eval_sweep parser."""
    parser.add_argument(
        "--explore-discovered",
        action="store_true",
        help="Sample bounded rotating chat-capable unaccounted models from provider cache.",
    )
    parser.add_argument(
        "--explore-split",
        default=default_split,
        help=f"Capacity split established/explore/recovery (default: {default_split}).",
    )
    parser.add_argument(
        "--explore-max-candidates",
        type=int,
        default=default_max_candidates,
        help=f"Max rotating exploration candidates per sweep (default: {default_max_candidates}).",
    )
    parser.add_argument(
        "--max-per-provider",
        type=int,
        default=None,
        help="Optional cap on sampled exploration candidates per provider.",
    )
    parser.add_argument(
        "--provider-cache", default=None, help="Path to provider_models_cache.json."
    )
    parser.add_argument("--explore-state", default=None, help="Path to explore_state.json.")


def extract_eval_explore_kwargs(
    args: Any, *, default_split: str, default_max_candidates: int
) -> dict[str, Any]:
    """Extract optional exploration keyword arguments from parsed CLI args."""
    if not getattr(args, "explore_discovered", False):
        return {}
    raw_cap = getattr(args, "max_per_provider", None)
    return {
        "explore_discovered": True,
        "explore_split": str(getattr(args, "explore_split", default_split)),
        "explore_max_candidates": int(
            getattr(args, "explore_max_candidates", default_max_candidates)
        ),
        "explore_max_per_provider": int(raw_cap) if raw_cap is not None else None,
        "provider_cache_path": getattr(args, "provider_cache", None),
        "explore_state_path": getattr(args, "explore_state", None),
    }
