"""Local-scoped discovered Ollama tag exploration planner."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .exploration_pools import catalog_entries
from .explore_state import DEFAULT_EXPLORE_MAX_OUTPUT_TOKENS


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


__all__ = ["plan_local_exploration_rotation"]
