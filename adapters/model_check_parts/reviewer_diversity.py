"""Greedy provider, pool, lineage, and canonical model-family diversity selection."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.contract_parts.lineage import (
    ModelLineagePolicy,
    canonical_model_family,
    canonical_provider_key,
    resolve_slot_family,
    resolve_slot_lineage,
)


def is_distinct_family_local_fallback(  # noqa: PLR0913
    drafter_entry: Mapping[str, Any] | None,
    checker_entry: Mapping[str, Any] | None,
    *,
    drafter_slot_id: str | None = None,
    checker_slot_id: str | None = None,
    drafter_upstream: str | None = None,
    checker_upstream: str | None = None,
    drafter_endpoint: str | None = None,
    checker_endpoint: str | None = None,
    policy: ModelLineagePolicy | None = None,
) -> bool:
    """Return True strictly for distinct-slot, distinct-family/lineage local_gpu pairs."""
    d_map = drafter_entry if isinstance(drafter_entry, Mapping) else {}
    c_map = checker_entry if isinstance(checker_entry, Mapping) else {}
    d_sid = (drafter_slot_id or str(d_map.get("model_id") or "")).strip()
    c_sid = (checker_slot_id or str(c_map.get("model_id") or "")).strip()
    if not (d_sid and c_sid and d_sid != c_sid):
        return False
    d_ep = (drafter_endpoint or str(d_map.get("endpoint_url") or "")).strip() or None
    c_ep = (checker_endpoint or str(c_map.get("endpoint_url") or "")).strip() or None
    d_prov = canonical_provider_key(
        str(d_map.get("provider") or ""), slot_id=d_sid, endpoint_url=d_ep, policy=policy
    )
    c_prov = canonical_provider_key(
        str(c_map.get("provider") or ""), slot_id=c_sid, endpoint_url=c_ep, policy=policy
    )
    if (d_prov, c_prov) != ("local_gpu", "local_gpu"):
        return False
    d_lin = resolve_slot_lineage(d_map, upstream_override=drafter_upstream, policy=policy)
    c_lin = resolve_slot_lineage(c_map, upstream_override=checker_upstream, policy=policy)
    d_fam = resolve_slot_family(d_map, upstream_override=drafter_upstream, policy=policy)
    c_fam = resolve_slot_family(c_map, upstream_override=checker_upstream, policy=policy)
    return bool(d_lin and c_lin and d_fam and c_fam and d_lin != c_lin and d_fam != c_fam)


def explicit_local_checker_fallback(  # noqa: PLR0913
    drafter_id: str,
    checker_id: str,
    models_by_id: Mapping[str, Mapping[str, Any]] | None,
    *,
    drafter_upstream: str | None = None,
    slot_upstreams: Mapping[str, str] | None = None,
    slot_endpoints: Mapping[str, str] | None = None,
) -> bool:
    """Return True when an explicit pair is a distinct-family local_gpu fallback."""
    by_id = models_by_id or {}
    if drafter_id not in by_id or checker_id not in by_id:
        return False
    ups = slot_upstreams if isinstance(slot_upstreams, Mapping) else {}
    eps = slot_endpoints if isinstance(slot_endpoints, Mapping) else {}
    return is_distinct_family_local_fallback(
        by_id[drafter_id],
        by_id[checker_id],
        drafter_slot_id=drafter_id,
        checker_slot_id=checker_id,
        drafter_upstream=drafter_upstream or ups.get(drafter_id),
        checker_upstream=ups.get(checker_id),
        drafter_endpoint=eps.get(drafter_id),
        checker_endpoint=eps.get(checker_id),
    )


def _strict_diversity_passes(
    distinct_provider: bool,
    distinct_pool: bool,
    distinct_lineage: bool,
    distinct_family: bool,
) -> list[tuple[bool, bool, bool, bool, str]]:
    """Return non-relaxing passes enforcing distinct provider and/or canonical family."""
    passes: list[tuple[bool, bool, bool, bool, str]] = []
    if distinct_provider and distinct_pool and distinct_family:
        passes.append((True, True, distinct_lineage, True, "distinct_provider_pool_and_family"))
    if distinct_provider and distinct_family:
        passes.append((True, False, distinct_lineage, True, "distinct_provider_and_family"))
    elif distinct_family:
        passes.append((False, False, distinct_lineage, True, "distinct_family"))
    elif distinct_provider and distinct_pool:
        passes.append((True, True, distinct_lineage, False, "distinct_provider_and_pool"))
    elif distinct_provider:
        passes.append((True, False, distinct_lineage, False, "distinct_provider"))
    return passes


def diversity_passes(
    distinct_provider: bool,
    distinct_pool: bool,
    distinct_lineage: bool,
    *,
    distinct_family: bool = True,
    allow_same_family: bool = False,
) -> list[tuple[bool, bool, bool, bool, str]]:
    """Return ordered ``(need_prov, need_pool, need_lin, need_fam, reason)`` passes."""
    if not allow_same_family and (distinct_provider or distinct_family):
        return _strict_diversity_passes(
            distinct_provider, distinct_pool, distinct_lineage, distinct_family
        )
    candidates = (
        (
            distinct_provider and distinct_pool and distinct_lineage,
            (True, True, True, distinct_family, "distinct_provider_pool_and_lineage"),
        ),
        (
            distinct_provider and distinct_lineage,
            (True, False, True, distinct_family, "distinct_provider_and_lineage"),
        ),
        (distinct_lineage, (False, False, True, False, "distinct_lineage")),
        (
            distinct_provider and distinct_pool,
            (True, True, False, False, "distinct_provider_and_pool"),
        ),
        (distinct_provider, (True, False, False, False, "distinct_provider")),
        (distinct_pool, (False, True, False, False, "distinct_pool")),
    )
    passes = [entry for enabled, entry in candidates if enabled]
    return [*passes, (False, False, False, False, "distinct_slot")]


def _candidate_passes_diversity(  # noqa: PLR0913
    model: Mapping[str, Any],
    *,
    provider_fn: Any,
    pool_fn: Any,
    default_upstreams: Mapping[str, str] | None,
    used: Mapping[str, set[str]],
    flags: tuple[bool, bool, bool, bool],
) -> bool:
    need_prov, need_pool, need_lin, need_fam = flags
    lin = resolve_slot_lineage(model, default_upstreams=default_upstreams)
    fam = resolve_slot_family(model, default_upstreams=default_upstreams)
    return (
        (not need_prov or provider_fn(model) not in used["provs"])
        and (not need_pool or pool_fn(model) not in used["pools"])
        and (not need_lin or not lin or lin not in used["lineages"])
        and (not need_fam or not fam or fam not in used["families"])
    )


def _seed_drafter_used(  # noqa: PLR0913
    drafter_slot_id: str,
    by_id: Mapping[str, Mapping[str, Any]],
    *,
    provider_fn: Any,
    pool_fn: Any,
    drafter_upstream: str | None,
    default_upstreams: Mapping[str, str] | None,
) -> dict[str, set[str]]:
    used: dict[str, set[str]] = {
        "slots": {drafter_slot_id} if drafter_slot_id else set(),
        "provs": set(),
        "pools": set(),
        "lineages": set(),
        "families": set(),
    }
    if drafter_slot_id in by_id:
        d_model = by_id[drafter_slot_id]
        used["provs"].add(provider_fn(d_model))
        used["pools"].add(pool_fn(d_model))
        if d_lin := resolve_slot_lineage(
            d_model, upstream_override=drafter_upstream, default_upstreams=default_upstreams
        ):
            used["lineages"].add(d_lin)
        if d_fam := resolve_slot_family(
            d_model, upstream_override=drafter_upstream, default_upstreams=default_upstreams
        ):
            used["families"].add(d_fam)
    elif drafter_upstream and (d_fam := canonical_model_family(drafter_upstream)):
        used["families"].add(d_fam)
    return used


def _record_reviewer_pick(  # noqa: PLR0913
    slot_id: str,
    reason: str,
    *,
    by_id: Mapping[str, Mapping[str, Any]],
    provider_fn: Any,
    pool_fn: Any,
    default_upstreams: Mapping[str, str] | None,
    selected: list[dict[str, Any]],
    used: dict[str, set[str]],
) -> None:
    model = by_id.get(slot_id, {"model_id": slot_id})
    prov, pool = provider_fn(model), pool_fn(model)
    up = str(model.get("upstream_model") or (default_upstreams or {}).get(slot_id) or "").strip()
    lin = resolve_slot_lineage(model, default_upstreams=default_upstreams)
    fam = resolve_slot_family(model, default_upstreams=default_upstreams)
    selected.append(
        {
            "slot_id": slot_id,
            "provider": prov,
            "pool_key": pool,
            "upstream_model": up,
            "canonical_lineage": lin,
            "canonical_family": fam,
            "selection_reason": reason,
        }
    )
    used["slots"].add(slot_id)
    used["provs"].add(prov)
    used["pools"].add(pool)
    if lin:
        used["lineages"].add(lin)
    if fam:
        used["families"].add(fam)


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
    require_distinct_family: bool = True,
    allow_same_family: bool = False,
    drafter_upstream: str | None = None,
    default_upstreams: Mapping[str, str] | None = None,
    explicit_checker_slot_id: str | None = None,
) -> list[dict[str, Any]]:
    """Greedily pick ``count`` reviewers enforcing provider, pool, lineage, and family rules."""
    selected: list[dict[str, Any]] = []
    used = _seed_drafter_used(
        drafter_slot_id,
        by_id,
        provider_fn=provider_fn,
        pool_fn=pool_fn,
        drafter_upstream=drafter_upstream,
        default_upstreams=default_upstreams,
    )
    pick_kw = {
        "by_id": by_id,
        "provider_fn": provider_fn,
        "pool_fn": pool_fn,
        "default_upstreams": default_upstreams,
        "selected": selected,
        "used": used,
    }
    if pinned := (explicit_checker_slot_id or "").strip():
        _record_reviewer_pick(pinned, "explicit", **pick_kw)
    for need_prov, need_pool, need_lin, need_fam, reason in diversity_passes(
        require_distinct_provider,
        require_distinct_pool,
        require_distinct_lineage,
        distinct_family=require_distinct_family,
        allow_same_family=allow_same_family,
    ):
        for slot_id in ranked_ids:
            if len(selected) >= count:
                return selected
            if slot_id not in used["slots"] and _candidate_passes_diversity(
                by_id[slot_id],
                provider_fn=provider_fn,
                pool_fn=pool_fn,
                default_upstreams=default_upstreams,
                used=used,
                flags=(need_prov, need_pool, need_lin, need_fam),
            ):
                _record_reviewer_pick(slot_id, reason, **pick_kw)
    return selected


__all__ = [
    "diversity_passes",
    "explicit_local_checker_fallback",
    "is_distinct_family_local_fallback",
    "pick_diverse_reviewers",
]
