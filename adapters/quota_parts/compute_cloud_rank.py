"""Feedback-candidate rerank and routing metadata for closed-loop compute cloud."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.model_check_parts.model_lineage import (
    canonical_provider_key,
    is_same_model_family,
    is_same_model_lineage,
)
from adapters.model_check_parts.routing_signals import index_feedback_slots
from adapters.quota_parts.compute_cloud_scoring import (
    failover_cooling_lineage_host,
    rank_slots_with_compute_cloud,
)
from adapters.quota_parts.compute_cloud_signals import (
    ANALYTICS_DB_PATH_ENV,
    DEFAULT_WAREHOUSE_PATH,
    load_calibrated_slot_weights,
    merge_empirical_slot_signals,
    resolve_readonly_telemetry_path,
    warehouse_signals,
)


def _model_index(models: Sequence[Mapping[str, Any]] | None) -> dict[str, Mapping[str, Any]]:
    return {
        str(item.get("model_id") or "").strip(): item
        for item in (models or ())
        if isinstance(item, Mapping) and str(item.get("model_id") or "").strip()
    }


def load_closed_loop_signals(
    by_id: Mapping[str, Mapping[str, Any]],
    active: Mapping[str, Any] | None,
    *,
    analytics_db_path: Path | str | None = None,
    calibration_path: Path | str | None = None,
) -> tuple[dict[str, dict[str, Any]], bool, bool]:
    """Load merged warehouse, reward-calibration, and feedback signals read-only."""
    wh_path = resolve_readonly_telemetry_path(
        analytics_db_path,
        env_var=ANALYTICS_DB_PATH_ENV,
        default_path=DEFAULT_WAREHOUSE_PATH,
    )
    wh = warehouse_signals(wh_path)
    cal = load_calibrated_slot_weights(calibration_path)
    fb_indexed = index_feedback_slots(active) if active is not None else {}
    merged = merge_empirical_slot_signals(
        {"slot_outcomes": fb_indexed} if fb_indexed else None,
        models_by_id=by_id,
        warehouse=wh,
        calibrated_weights=cal,
    )
    return merged, bool(wh), bool(cal)


def _keep_prior_order(
    loaded_local_models: Collection[str] | None,
    ratios: Sequence[float],
    *,
    has_closed_loop_signals: bool,
) -> bool:
    if has_closed_loop_signals or loaded_local_models is not None:
        return False
    spread = (max(ratios) - min(ratios)) if ratios else 0.0
    return spread <= 0.0


def rerank_feedback_candidates(  # noqa: PLR0913
    ordered: Sequence[str],
    models: Sequence[Mapping[str, Any]] | None,
    active: Mapping[str, Any] | None,
    quota_state: Mapping[str, Any] | None,
    *,
    loaded_local_models: Collection[str] | None = None,
    expected_batch_size: int = 1,
    analytics_db_path: Path | str | None = None,
    calibration_path: Path | str | None = None,
) -> list[str]:
    """Rerank feedback candidates via smooth warehouse, calibration, VRAM, and headroom utility."""
    by_id = _model_index(models)
    if not by_id:
        return list(ordered)
    stats, wh_loaded, cal_loaded = load_closed_loop_signals(
        by_id,
        active,
        analytics_db_path=analytics_db_path,
        calibration_path=calibration_path,
    )
    ranked, headroom = rank_slots_with_compute_cloud(
        ordered,
        by_id,
        stats_by_slot=stats,
        quota_state=quota_state,
        loaded_local_models=loaded_local_models,
        expected_batch_size=expected_batch_size,
    )
    known = [sid for sid in ordered if sid in by_id]
    ratios = [float(headroom.get(sid, 1.0)) for sid in known]
    if _keep_prior_order(
        loaded_local_models,
        ratios,
        has_closed_loop_signals=wh_loaded or cal_loaded,
    ):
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
    loaded_local_models: Collection[str] | None = None,
    expected_batch_size: int = 1,
    analytics_db_path: Path | str | None = None,
    calibration_path: Path | str | None = None,
) -> dict[str, Any]:
    """Record headroom, lineage alternatives, and closed-loop telemetry provenance."""
    stats, wh_loaded, cal_loaded = load_closed_loop_signals(
        by_id,
        active,
        analytics_db_path=analytics_db_path,
        calibration_path=calibration_path,
    )
    ranked_cloud, headroom = rank_slots_with_compute_cloud(
        ranked,
        by_id,
        stats_by_slot=stats,
        quota_state=quota_state,
        loaded_local_models=loaded_local_models,
        expected_batch_size=expected_batch_size,
    )
    _primary, alts = failover_cooling_lineage_host(drafter, ranked_cloud or ranked, by_id, headroom)
    meta["headroom_ratio"] = round(float(headroom.get(drafter, 1.0)), 4)
    meta["lineage_host_alternatives"] = alts
    meta["feedback_ranked_candidates"] = ranked_cloud or list(ranked)
    meta["warehouse_signals_loaded"] = wh_loaded
    meta["calibrated_weights_loaded"] = cal_loaded
    meta["catalogs_mutated"] = False
    return meta


def _slot_canonical_provider(slot_id: str, by_id: Mapping[str, Mapping[str, Any]]) -> str:
    entry = by_id.get(slot_id, {})
    return canonical_provider_key(
        str(entry.get("provider") or ""),
        slot_id=slot_id,
        endpoint_url=str(entry.get("endpoint_url") or "") or None,
    )


def _is_distinct_provider(
    drafter_prov: str, cid: str, by_id: Mapping[str, Mapping[str, Any]]
) -> bool:
    c_prov = _slot_canonical_provider(cid, by_id)
    return not (drafter_prov and c_prov and c_prov == drafter_prov)


def _is_distinct_family(
    drafter_up: str | None, cid: str, by_id: Mapping[str, Mapping[str, Any]]
) -> bool:
    return not is_same_model_family(
        drafter_up, str(by_id.get(cid, {}).get("upstream_model") or "") or None
    )


def _is_distinct_lineage(
    drafter_up: str | None, cid: str, by_id: Mapping[str, Mapping[str, Any]]
) -> bool:
    return not is_same_model_lineage(
        drafter_up, str(by_id.get(cid, {}).get("upstream_model") or "") or None
    )


def _first_matching_slot(others: Sequence[str], preds: Sequence[Any]) -> str:
    for pred in preds:
        for cid in others:
            if pred(cid):
                return cid
    return ""


def select_distinct_feedback_checker(
    drafter: str,
    ranked: Sequence[str],
    by_id: Mapping[str, Mapping[str, Any]],
    *,
    allow_same_family: bool = False,
) -> str:
    """Pick a checker with distinct canonical provider and model family unless opted in."""
    d_prov = _slot_canonical_provider(drafter, by_id)
    d_up = str(by_id.get(drafter, {}).get("upstream_model") or "").strip() or None
    others = [c for c in ranked if c != drafter]
    if not others:
        return drafter if allow_same_family else ""

    def _both(cid: str) -> bool:
        return _is_distinct_provider(d_prov, cid, by_id) and _is_distinct_family(d_up, cid, by_id)

    preds: tuple[Any, ...] = (
        (
            _both,
            lambda c: _is_distinct_family(d_up, c, by_id),
            lambda c: _is_distinct_lineage(d_up, c, by_id),
            lambda c: _is_distinct_provider(d_prov, c, by_id),
        )
        if allow_same_family
        else (_both,)
    )
    if match := _first_matching_slot(others, preds):
        return match
    return others[0] if allow_same_family else ""


def has_closed_loop_signals(
    by_id: Mapping[str, Mapping[str, Any]],
    *,
    analytics_db_path: Path | str | None = None,
    calibration_path: Path | str | None = None,
) -> bool:
    """Return True when read-only warehouse or calibrated weights exist for routing."""
    _merged, wh_ok, cal_ok = load_closed_loop_signals(
        by_id,
        None,
        analytics_db_path=analytics_db_path,
        calibration_path=calibration_path,
    )
    return wh_ok or cal_ok


def build_feedback_selection_meta(  # noqa: PLR0913
    *,
    drafter_slot_id: str | None,
    checker_slot_id: str | None,
    prefer_distinct_checker: bool,
    ranked: Sequence[str],
    by_id: Mapping[str, Mapping[str, Any]],
    active: Mapping[str, Any] | None,
    quota_state: Mapping[str, Any] | None,
    role_meta_fn: Any,
    loaded_local_models: Collection[str] | None = None,
    expected_batch_size: int = 1,
    analytics_db_path: Path | str | None = None,
    calibration_path: Path | str | None = None,
    allow_same_family: bool = False,
) -> tuple[str, str, dict[str, Any]]:
    """Resolve drafter/checker pair and assemble compute-cloud enriched router metadata."""
    d_pin, c_pin = (drafter_slot_id or "").strip(), (checker_slot_id or "").strip()
    drafter = d_pin or ranked[0]
    other = select_distinct_feedback_checker(
        drafter, ranked, by_id, allow_same_family=allow_same_family
    )
    checker = c_pin or (
        other if prefer_distinct_checker else (ranked[0] if allow_same_family else other)
    )
    meta = {
        "router_id": "empirical_feedback_router",
        "routing_feedback_applied": True,
        "feedback_ranked_candidates": list(ranked),
        "drafter": role_meta_fn(drafter, bool(d_pin), by_id.get(drafter, {}), list(ranked)),
        "checker": role_meta_fn(checker, bool(c_pin), by_id.get(checker, {}), list(ranked)),
    }
    attach_feedback_compute_cloud_meta(
        meta,
        drafter=drafter,
        ranked=ranked,
        by_id=by_id,
        active=active,
        quota_state=quota_state,
        loaded_local_models=loaded_local_models,
        expected_batch_size=expected_batch_size,
        analytics_db_path=analytics_db_path,
        calibration_path=calibration_path,
    )
    return drafter, checker, meta


__all__ = [
    "attach_feedback_compute_cloud_meta",
    "build_feedback_selection_meta",
    "has_closed_loop_signals",
    "load_closed_loop_signals",
    "rerank_feedback_candidates",
    "select_distinct_feedback_checker",
]
