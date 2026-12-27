"""Feedback-candidate rerank and routing metadata for headroom-aware compute cloud."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from adapters.model_check_parts.model_lineage import (
    canonical_provider_key,
    is_same_model_lineage,
)
from adapters.model_check_parts.routing_signals import index_feedback_slots
from adapters.quota_parts.compute_cloud_scoring import (
    failover_cooling_lineage_host,
    rank_slots_with_compute_cloud,
)


def _model_index(models: Sequence[Mapping[str, Any]] | None) -> dict[str, Mapping[str, Any]]:
    return {
        str(item.get("model_id") or "").strip(): item
        for item in (models or ())
        if isinstance(item, Mapping) and str(item.get("model_id") or "").strip()
    }


def _keep_prior_order(loaded_local_models: Collection[str] | None, ratios: Sequence[float]) -> bool:
    spread = (max(ratios) - min(ratios)) if ratios else 0.0
    return loaded_local_models is not None or spread <= 0.0


def rerank_feedback_candidates(  # noqa: PLR0913
    ordered: Sequence[str],
    models: Sequence[Mapping[str, Any]] | None,
    active: Mapping[str, Any] | None,
    quota_state: Mapping[str, Any] | None,
    *,
    loaded_local_models: Collection[str] | None = None,
) -> list[str]:
    """Rerank feedback candidates by live headroom when pool ratios actually differ."""
    by_id = _model_index(models)
    if not by_id:
        return list(ordered)
    stats = index_feedback_slots(active) if active is not None else {}
    ranked, headroom = rank_slots_with_compute_cloud(
        ordered, by_id, stats_by_slot=stats, quota_state=quota_state
    )
    known = [sid for sid in ordered if sid in by_id]
    ratios = [float(headroom.get(sid, 1.0)) for sid in known]
    if _keep_prior_order(loaded_local_models, ratios):
        ranked = known
    if not ranked:
        return list(ordered)
    primary, _alts = failover_cooling_lineage_host(ranked[0], ranked, by_id, headroom)
    return [primary, *[sid for sid in ranked if sid != primary]]


def attach_feedback_compute_cloud_meta(  # noqa: PLR0913
    meta: dict[str, Any],
    *,
    drafter: str,
    ranked: Sequence[str],
    by_id: Mapping[str, Mapping[str, Any]],
    active: Mapping[str, Any] | None,
    quota_state: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Record headroom and lineage-host alternatives on feedback routing metadata."""
    stats = index_feedback_slots(active) if active is not None else {}
    ranked_cloud, headroom = rank_slots_with_compute_cloud(
        ranked, by_id, stats_by_slot=stats, quota_state=quota_state
    )
    _primary, alts = failover_cooling_lineage_host(drafter, ranked_cloud or ranked, by_id, headroom)
    meta["headroom_ratio"] = round(float(headroom.get(drafter, 1.0)), 4)
    meta["lineage_host_alternatives"] = alts
    meta["feedback_ranked_candidates"] = ranked_cloud or list(ranked)
    return meta


def select_distinct_feedback_checker(
    drafter: str, ranked: Sequence[str], by_id: Mapping[str, Mapping[str, Any]]
) -> str:
    """Pick a checker with distinct canonical provider and lineage when available."""
    d_entry = by_id.get(drafter, {})
    d_prov = canonical_provider_key(
        str(d_entry.get("provider") or ""),
        slot_id=drafter,
        endpoint_url=str(d_entry.get("endpoint_url") or "") or None,
    )
    d_up = str(d_entry.get("upstream_model") or "").strip() or None
    others = [c for c in ranked if c != drafter]
    if not others:
        return drafter

    def _diff_prov(cid: str) -> bool:
        c_entry = by_id.get(cid, {})
        c_prov = canonical_provider_key(
            str(c_entry.get("provider") or ""),
            slot_id=cid,
            endpoint_url=str(c_entry.get("endpoint_url") or "") or None,
        )
        return bool(d_prov and c_prov != d_prov)

    def _diff_lin(cid: str) -> bool:
        return not is_same_model_lineage(
            d_up, str(by_id.get(cid, {}).get("upstream_model") or "") or None
        )

    for pred in (lambda c: _diff_prov(c) and _diff_lin(c), _diff_lin, _diff_prov):
        if match := next((c for c in others if pred(c)), ""):
            return match
    return others[0]


__all__ = [
    "attach_feedback_compute_cloud_meta",
    "rerank_feedback_candidates",
    "select_distinct_feedback_checker",
]
