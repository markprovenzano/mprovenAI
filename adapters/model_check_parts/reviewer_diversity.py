"""Greedy provider, pool, and canonical-lineage diversity selection for reviewers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .model_lineage import resolve_slot_lineage


def diversity_passes(
    distinct_provider: bool, distinct_pool: bool, distinct_lineage: bool
) -> list[tuple[bool, bool, bool, str]]:
    """Return ordered ``(need_provider, need_pool, need_lineage, reason)`` selection passes."""
    passes: list[tuple[bool, bool, bool, str]] = []
    if distinct_provider and distinct_pool and distinct_lineage:
        passes.append((True, True, True, "distinct_provider_pool_and_lineage"))
    if distinct_provider and distinct_lineage:
        passes.append((True, False, True, "distinct_provider_and_lineage"))
    if distinct_lineage:
        passes.append((False, False, True, "distinct_lineage"))
    if distinct_provider and distinct_pool:
        passes.append((True, True, False, "distinct_provider_and_pool"))
    if distinct_provider:
        passes.append((True, False, False, "distinct_provider"))
    if distinct_pool:
        passes.append((False, True, False, "distinct_pool"))
    return [*passes, (False, False, False, "distinct_slot")]


def _candidate_passes_diversity(  # noqa: PLR0913
    model: Mapping[str, Any],
    *,
    provider_fn: Any,
    pool_fn: Any,
    default_upstreams: Mapping[str, str] | None,
    used_provs: set[str],
    used_pools: set[str],
    used_lineages: set[str],
    flags: tuple[bool, bool, bool],
) -> bool:
    need_prov, need_pool, need_lin = flags
    lin = resolve_slot_lineage(model, default_upstreams=default_upstreams)
    return (
        (not need_prov or provider_fn(model) not in used_provs)
        and (not need_pool or pool_fn(model) not in used_pools)
        and (not need_lin or not lin or lin not in used_lineages)
    )


def pick_diverse_reviewers(  # noqa: PLR0913
    ranked_ids: Sequence[str],
    by_id: Mapping[str, Mapping[str, Any]],
    *,
    provider_fn: Any,
    pool_fn: Any,
    drafter_slot_id: str,
    count: int,
    require_distinct_provider: bool,
    require_distinct_pool: bool,
    require_distinct_lineage: bool = True,
    drafter_upstream: str | None = None,
    default_upstreams: Mapping[str, str] | None = None,
    explicit_checker_slot_id: str | None = None,
) -> list[dict[str, Any]]:
    """Greedily pick ``count`` reviewers enforcing provider, pool, and canonical lineage rules."""
    selected: list[dict[str, Any]] = []
    used_slots: set[str] = {drafter_slot_id} if drafter_slot_id else set()
    used_provs: set[str] = set()
    used_pools: set[str] = set()
    used_lineages: set[str] = set()
    if drafter_slot_id in by_id:
        d_model = by_id[drafter_slot_id]
        used_provs.add(provider_fn(d_model))
        used_pools.add(pool_fn(d_model))
        if d_lin := resolve_slot_lineage(
            d_model, upstream_override=drafter_upstream, default_upstreams=default_upstreams
        ):
            used_lineages.add(d_lin)

    def _add(slot_id: str, reason: str) -> None:
        model = by_id.get(slot_id, {"model_id": slot_id})
        prov, pool = provider_fn(model), pool_fn(model)
        up = str(
            model.get("upstream_model") or (default_upstreams or {}).get(slot_id) or ""
        ).strip()
        lin = resolve_slot_lineage(model, default_upstreams=default_upstreams)
        selected.append(
            {
                "slot_id": slot_id,
                "provider": prov,
                "pool_key": pool,
                "upstream_model": up,
                "canonical_lineage": lin,
                "selection_reason": reason,
            }
        )
        used_slots.add(slot_id)
        used_provs.add(prov)
        used_pools.add(pool)
        if lin:
            used_lineages.add(lin)

    if pinned := (explicit_checker_slot_id or "").strip():
        _add(pinned, "explicit")
    for need_prov, need_pool, need_lin, reason in diversity_passes(
        require_distinct_provider, require_distinct_pool, require_distinct_lineage
    ):
        for slot_id in ranked_ids:
            if len(selected) >= count:
                return selected
            if slot_id not in used_slots and _candidate_passes_diversity(
                by_id[slot_id],
                provider_fn=provider_fn,
                pool_fn=pool_fn,
                default_upstreams=default_upstreams,
                used_provs=used_provs,
                used_pools=used_pools,
                used_lineages=used_lineages,
                flags=(need_prov, need_pool, need_lin),
            ):
                _add(slot_id, reason)
    return selected


__all__ = ["diversity_passes", "pick_diverse_reviewers"]
