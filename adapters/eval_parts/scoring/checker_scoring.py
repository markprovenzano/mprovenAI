"""Unified data-driven, VRAM-aware checker scoring with zero static cloud/local bias."""

from __future__ import annotations

import time
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from adapters.contract_parts.lineage import (
    canonical_provider_key,
    is_same_model_family,
    is_same_model_lineage,
    normalize_model_lineage,
)
from adapters.model_check_parts.routing import (
    cooled_slot_ids,
    estimate_vram_eviction_penalty_ms,
    index_feedback_slots,
    quarantined_slot_ids,
)
from adapters.quota_parts.buckets import derive_bucket_key, derive_pool_key

_NEUTRAL_QUALITY_PRIOR = 0.75
_LATENCY_SCALE_MS = 2000.0
_COST_WEIGHT = 50.0


def _opt_float(val: Any) -> float | None:
    return float(val) if not isinstance(val, bool) and isinstance(val, int | float) else None


def _calibration_quality(
    slot_id: str,
    slot_map: Mapping[str, Mapping[str, Any]],
    feedback: Mapping[str, Any] | None,
) -> float:
    stats = slot_map.get(slot_id)
    pass_rate = _NEUTRAL_QUALITY_PRIOR
    verdict_rate = _NEUTRAL_QUALITY_PRIOR
    if isinstance(stats, Mapping):
        samples = int(stats.get("sample_count", stats.get("requests", 0)) or 0)
        if samples > 0:
            pass_rate = _opt_float(stats.get("pass_rate")) or 0.0
            v_raw = _opt_float(stats.get("verdict_compliance_rate"))
            verdict_rate = v_raw if v_raw is not None else pass_rate
    rs_rate = 0.0
    fp_rate = 0.0
    if isinstance(feedback, Mapping):
        for prof in feedback.get("skill_lift_profiles") or ():
            if isinstance(prof, Mapping) and str(prof.get("slot_id") or "").strip() == slot_id:
                rs_rate = max(rs_rate, _opt_float(prof.get("rubber_stamp_rate")) or 0.0)
                fp_rate = max(fp_rate, _opt_float(prof.get("false_positive_rate")) or 0.0)
    calibration_term = max(0.0, 1.0 - rs_rate - fp_rate)
    return round(0.45 * pass_rate + 0.35 * verdict_rate + 0.20 * calibration_term, 4)


def _base_latency_ms(
    slot_id: str,
    entry: Mapping[str, Any],
    slot_map: Mapping[str, Mapping[str, Any]],
) -> float:
    stats = slot_map.get(slot_id)
    if isinstance(stats, Mapping):
        for key in ("warm_p50_ms", "median_latency_ms"):
            val = _opt_float(stats.get(key))
            if val is not None and val > 0.0:
                return val
    p95 = _opt_float(entry.get("latency_p95_ms"))
    return p95 if p95 is not None and p95 > 0.0 else 1000.0


def _cost_per_success_usd(
    slot_id: str,
    entry: Mapping[str, Any],
    slot_map: Mapping[str, Mapping[str, Any]],
) -> float:
    stats = slot_map.get(slot_id)
    if isinstance(stats, Mapping):
        if (cps := _opt_float(stats.get("cost_per_verified_success_usd"))) is not None and cps >= 0:
            return cps
        est = _opt_float(stats.get("estimated_cost_usd"))
        samples = max(1, int(stats.get("sample_count", stats.get("requests", 1)) or 1))
        if est is not None and est >= 0.0:
            return est / samples
    in_c = _opt_float(entry.get("cost_per_1m_input")) or 0.0
    out_c = _opt_float(entry.get("cost_per_1m_output")) or 0.0
    return max(0.0, (in_c + out_c) / 1000.0)


def _pool_pressure_count(entry: Mapping[str, Any], quota_state: Mapping[str, Any] | None) -> int:
    if not isinstance(quota_state, Mapping):
        return 0
    ep = str(entry.get("endpoint_url") or "").strip() or None
    sec = str(entry.get("secret_ref") or "").strip() or None
    prov = str(entry.get("provider") or "").strip()
    pkey = derive_pool_key(
        provider=prov,
        endpoint_url=ep,
        secret_ref=sec,
        quota_pool_key=str(entry.get("quota_pool_key") or "").strip() or None,
    )
    bkey = derive_bucket_key(
        provider=prov,
        endpoint_url=ep,
        secret_ref=sec,
        quota_bucket_key=str(entry.get("quota_bucket_key") or "").strip() or None,
    )
    pressure = 0
    for sec_name, key in (("pools", pkey), ("buckets", bkey)):
        rows = quota_state.get(sec_name)
        row = rows.get(key) if isinstance(rows, Mapping) else None
        if isinstance(row, Mapping):
            pressure = max(pressure, int(row.get("consecutive_pressure") or 0))
    return pressure


def score_checker_candidate(  # noqa: PLR0913
    candidate_slot_id: str,
    candidate_entry: Mapping[str, Any],
    *,
    drafter_slot_id: str,
    drafter_entry: Mapping[str, Any],
    drafter_upstream: str | None = None,
    candidate_upstream: str | None = None,
    drafter_endpoint: str | None = None,
    candidate_endpoint: str | None = None,
    loaded_local_models: Collection[str] | None = None,
    vram_entries: Sequence[Mapping[str, Any]] | None = None,
    vram_capacity_bytes: int | None = None,
    local_slot_ids: Collection[str] | None = None,
    feedback: Mapping[str, Any] | None = None,
    quota_state: Mapping[str, Any] | None = None,
    cooled_slots: Collection[str] = (),
    quarantined_slots: Collection[str] = (),
) -> dict[str, Any]:
    """Compute one unified empirical checker utility score across local and cloud candidates."""
    slot_map = index_feedback_slots(feedback)
    d_ep = drafter_endpoint or str(drafter_entry.get("endpoint_url") or "").strip() or None
    c_ep = candidate_endpoint or str(candidate_entry.get("endpoint_url") or "").strip() or None
    d_up = drafter_upstream or str(drafter_entry.get("upstream_model") or "").strip() or None
    c_up = candidate_upstream or str(candidate_entry.get("upstream_model") or "").strip() or None
    quality = _calibration_quality(candidate_slot_id, slot_map, feedback)
    base_ms = _base_latency_ms(candidate_slot_id, candidate_entry, slot_map)
    evict_ms = estimate_vram_eviction_penalty_ms(
        drafter_slot_id=drafter_slot_id,
        candidate_slot_id=candidate_slot_id,
        drafter_endpoint=d_ep,
        candidate_endpoint=c_ep,
        drafter_upstream=d_up,
        candidate_upstream=c_up,
        loaded_local_models=loaded_local_models,
        vram_entries=vram_entries,
        vram_capacity_bytes=vram_capacity_bytes,
        local_slot_ids=local_slot_ids,
        slot_map=slot_map,
    )
    expected_ms = round(base_ms + evict_ms, 1)
    cost_usd = _cost_per_success_usd(candidate_slot_id, candidate_entry, slot_map)
    d_prov = canonical_provider_key(
        str(drafter_entry.get("provider") or ""),
        slot_id=drafter_slot_id,
        endpoint_url=d_ep,
    )
    c_prov = canonical_provider_key(
        str(candidate_entry.get("provider") or ""),
        slot_id=candidate_slot_id,
        endpoint_url=c_ep,
    )
    same_family = is_same_model_lineage(d_up, c_up) or is_same_model_family(d_up, c_up)
    distinct_model = (not same_family) and (
        bool(d_up and c_up and d_up.lower() != c_up.lower())
        or (candidate_slot_id != drafter_slot_id)
    )
    distinct_prov = (
        d_prov != c_prov
        if (d_prov and c_prov)
        else (
            candidate_slot_id != drafter_slot_id
            and not (c_prov == "local_gpu" and d_prov == "local_gpu")
        )
    )
    diversity = (0.5 if distinct_model else 0.0) + (0.5 if distinct_prov else 0.0)
    latency_score = 1.0 / (1.0 + expected_ms / _LATENCY_SCALE_MS)
    cost_score = 1.0 / (1.0 + cost_usd * _COST_WEIGHT)
    pressure = _pool_pressure_count(candidate_entry, quota_state)
    utility = round(
        0.45 * quality
        + 0.35 * latency_score
        + 0.15 * cost_score
        + 0.05 * diversity
        - 0.15 * min(3, pressure),
        6,
    )
    return {
        "slot_id": candidate_slot_id,
        "utility_score": utility,
        "calibration_quality": quality,
        "base_p50_ms": base_ms,
        "vram_eviction_penalty_ms": evict_ms,
        "expected_latency_ms": expected_ms,
        "cost_per_verified_success_usd": round(cost_usd, 6),
        "diversity_bonus": diversity,
        "canonical_lineage": normalize_model_lineage(c_up),
        "same_lineage": same_family,
        "same_family": same_family,
        "distinct_provider": distinct_prov,
        "is_local": c_prov == "local_gpu",
        "cooling": candidate_slot_id in cooled_slots,
        "blocked": candidate_slot_id in quarantined_slots,
    }


def rank_checker_candidates(  # noqa: PLR0913
    drafter_slot_id: str,
    candidate_slot_ids: Sequence[str],
    models_by_id: Mapping[str, Mapping[str, Any]],
    *,
    drafter_upstream: str | None = None,
    slot_upstreams: Mapping[str, str] | None = None,
    slot_endpoints: Mapping[str, str] | None = None,
    loaded_local_models: Collection[str] | None = None,
    vram_entries: Sequence[Mapping[str, Any]] | None = None,
    vram_capacity_bytes: int | None = None,
    local_slot_ids: Collection[str] | None = None,
    feedback: Mapping[str, Any] | None = None,
    quota_state: Mapping[str, Any] | None = None,
    require_distinct_provider: bool = False,
    require_distinct_lineage: bool = True,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Rank candidate checkers by lineage/provider diversity, VRAM cost, utility, and headroom."""
    moment = time.time() if now is None else float(now)
    models = list(models_by_id.values())
    cooled = (
        cooled_slot_ids(quota_state, models, moment) if isinstance(quota_state, Mapping) else set()
    )
    quarantined = quarantined_slot_ids(feedback)
    d_entry = models_by_id.get(drafter_slot_id, {"model_id": drafter_slot_id})
    ups, eps = slot_upstreams or {}, slot_endpoints or {}
    scored: list[tuple[tuple[int, int, int, int, float, int], dict[str, Any]]] = []
    for idx, cid in enumerate(candidate_slot_ids):
        if cid == drafter_slot_id:
            continue
        row = score_checker_candidate(
            cid,
            models_by_id.get(cid, {"model_id": cid}),
            drafter_slot_id=drafter_slot_id,
            drafter_entry=d_entry,
            drafter_upstream=drafter_upstream or ups.get(drafter_slot_id),
            candidate_upstream=ups.get(cid),
            drafter_endpoint=eps.get(drafter_slot_id),
            candidate_endpoint=eps.get(cid),
            loaded_local_models=loaded_local_models,
            vram_entries=vram_entries,
            vram_capacity_bytes=vram_capacity_bytes,
            local_slot_ids=local_slot_ids,
            feedback=feedback,
            quota_state=quota_state,
            cooled_slots=cooled,
            quarantined_slots=quarantined,
        )
        scored.append(
            (
                (
                    int(row["blocked"]),
                    int(row["cooling"]),
                    int(require_distinct_lineage and bool(row["same_lineage"])),
                    int(require_distinct_provider and not bool(row["distinct_provider"])),
                    -float(row["utility_score"]),
                    idx,
                ),
                row,
            )
        )
    scored.sort(key=lambda item: item[0])
    return [row for _key, row in scored]


def _fallback_without_catalog(
    drafter_slot_id: str,
    pool: Sequence[str],
    offset: int,
    drafter_upstream: str | None,
    slot_upstreams: Mapping[str, str] | None,
) -> tuple[str, bool]:
    ups = slot_upstreams or {}
    d_up = drafter_upstream or ups.get(drafter_slot_id)
    valid = [
        cid
        for cid in pool
        if not (d_up and ups.get(cid) and is_same_model_family(d_up, ups.get(cid)))
    ]
    return (valid[offset % len(valid)], False) if valid else ("", False)


def _select_from_ranked(
    drafter_slot_id: str,
    ranked: Sequence[Mapping[str, Any]],
    models_by_id: Mapping[str, Mapping[str, Any]],
    slot_endpoints: Mapping[str, str] | None,
    offset: int,
) -> tuple[str, bool]:
    healthy = [r for r in ranked if not r["blocked"] and not r["same_lineage"]]
    if cross_prov := [r for r in healthy if r["distinct_provider"]]:
        return str(cross_prov[offset % len(cross_prov)]["slot_id"]), False
    if not (local_distinct := [r for r in healthy if r["is_local"]]):
        return "", False
    d_entry = models_by_id.get(drafter_slot_id, {"model_id": drafter_slot_id})
    d_ep = (slot_endpoints or {}).get(drafter_slot_id) or str(d_entry.get("endpoint_url") or "")
    d_prov = canonical_provider_key(
        str(d_entry.get("provider") or ""), slot_id=drafter_slot_id, endpoint_url=d_ep or None
    )
    return str(local_distinct[offset % len(local_distinct)]["slot_id"]), d_prov == "local_gpu"


def select_ready_diverse_checker(  # noqa: PLR0913
    drafter_slot_id: str,
    candidate_slot_ids: Sequence[str],
    models_by_id: Mapping[str, Mapping[str, Any]],
    *,
    offset: int = 0,
    drafter_upstream: str | None = None,
    slot_upstreams: Mapping[str, str] | None = None,
    slot_endpoints: Mapping[str, str] | None = None,
    loaded_local_models: Collection[str] | None = None,
    local_slot_ids: Collection[str] | None = None,
    excluded_slots: Collection[str] = (),
    feedback: Mapping[str, Any] | None = None,
    quota_state: Mapping[str, Any] | None = None,
) -> tuple[str, bool]:
    """Select one ready, non-quarantined, distinct-lineage checker or ``('', False)``."""
    blocked = {drafter_slot_id, *{str(s).strip() for s in excluded_slots if str(s).strip()}}
    pool = [cid for cid in dict.fromkeys(candidate_slot_ids) if cid and cid not in blocked]
    if not pool:
        return "", False
    if not models_by_id:
        return _fallback_without_catalog(
            drafter_slot_id, pool, offset, drafter_upstream, slot_upstreams
        )
    ranked = rank_checker_candidates(
        drafter_slot_id,
        pool,
        models_by_id,
        drafter_upstream=drafter_upstream,
        slot_upstreams=slot_upstreams,
        slot_endpoints=slot_endpoints,
        loaded_local_models=loaded_local_models,
        local_slot_ids=local_slot_ids,
        feedback=feedback,
        quota_state=quota_state,
        require_distinct_provider=True,
        require_distinct_lineage=True,
    )
    return _select_from_ranked(drafter_slot_id, ranked, models_by_id, slot_endpoints, offset)


__all__ = [
    "estimate_vram_eviction_penalty_ms",
    "rank_checker_candidates",
    "score_checker_candidate",
    "select_ready_diverse_checker",
]
