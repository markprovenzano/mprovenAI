"""Strictly dynamic, closed-loop data-driven route and admission selection for SYS-001."""

from __future__ import annotations

import time
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.model_check_parts.constants import DEFAULT_HARNESSES_CATALOG_PATH
from adapters.model_check_parts.model_lineage import (
    canonical_model_family,
    canonical_provider_key,
    normalize_model_lineage,
)
from adapters.model_check_parts.reviewer_routing import (
    resolve_reviewer_policy,
    select_cross_provider_reviewers,
)
from adapters.model_check_parts.vram_routing import recommended_skills_for_slot
from adapters.quota_parts.admission import AdmissionDecision, TelemetryAdmissionController
from adapters.quota_parts.compute_cloud import (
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
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_check_rules.distinct_model_family import distinct_model_family_check

_DEFAULT_SLA_LATENCY_MS = 15000
_DEFAULT_SLA_COST_USD = 0.5
_DEFAULT_SLA_PASS_RATE = 0.8


def _extract_models(
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    raw = (
        models_catalog.get("models", []) if isinstance(models_catalog, Mapping) else models_catalog
    )
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [dict(m) for m in raw if isinstance(m, Mapping) and str(m.get("model_id") or "").strip()]


def resolve_task_class_sla(
    harness_id: str = "dev",
    task_class: str = "standard",
    *,
    harnesses_catalog: Mapping[str, Any] | None = None,
    harnesses_catalog_path: Path | None = None,
) -> dict[str, Any]:
    """Resolve declarative task-class latency and cost SLA bounds from ``harnesses.json``."""
    catalog = harnesses_catalog
    if catalog is None:
        loaded, err = load_catalog_payload(harnesses_catalog_path or DEFAULT_HARNESSES_CATALOG_PATH)
        catalog = loaded if err is None and isinstance(loaded, Mapping) else {}
    entries = catalog.get("harnesses") if isinstance(catalog, Mapping) else ()
    profile = next(
        (
            item
            for item in (entries or ())
            if isinstance(item, Mapping) and str(item.get("harness_id") or "") == harness_id
        ),
        {},
    )
    sla_map = profile.get("task_class_sla_policy")
    clean_class = str(task_class or "standard").strip().lower() or "standard"
    chosen = sla_map.get(clean_class) if isinstance(sla_map, Mapping) else None
    if not isinstance(chosen, Mapping) and isinstance(sla_map, Mapping):
        chosen = sla_map.get("standard")
    if isinstance(chosen, Mapping):
        return {
            "task_class": clean_class,
            "latency_budget_ms": int(chosen.get("latency_budget_ms") or _DEFAULT_SLA_LATENCY_MS),
            "max_cost_usd": float(chosen.get("max_cost_usd", _DEFAULT_SLA_COST_USD)),
            "min_pass_rate": float(chosen.get("min_pass_rate", _DEFAULT_SLA_PASS_RATE)),
        }
    return {
        "task_class": clean_class,
        "latency_budget_ms": _DEFAULT_SLA_LATENCY_MS,
        "max_cost_usd": float(profile.get("max_cost_usd_per_run", _DEFAULT_SLA_COST_USD)),
        "min_pass_rate": _DEFAULT_SLA_PASS_RATE,
    }


def load_warehouse_slot_signals(analytics_db_path: Path | str | None) -> dict[str, dict[str, Any]]:
    """Read empirical per-slot capability metrics read-only from ``eval_warehouse.sqlite``."""
    resolved = resolve_readonly_telemetry_path(
        analytics_db_path,
        env_var=ANALYTICS_DB_PATH_ENV,
        default_path=DEFAULT_WAREHOUSE_PATH,
    )
    raw = warehouse_signals(resolved)
    return {
        sid: {"model_id": sid, **{k: v for k, v in row.items() if k != "by_upstream"}}
        for sid, row in raw.items()
    }


def _filter_diverse_reviewers(
    drafter_id: str,
    drafter_up: str | None,
    reviewers: Sequence[dict[str, Any]],
    by_id: Mapping[str, Mapping[str, Any]],
    *,
    allow_same_family: bool,
) -> list[dict[str, Any]]:
    """Enforce ``distinct_model_family_gate`` and attach lineage/family metadata."""
    d_entry = by_id[drafter_id]
    d_prov = canonical_provider_key(
        str(d_entry.get("provider") or ""),
        slot_id=drafter_id,
        endpoint_url=str(d_entry.get("endpoint_url") or "") or None,
    )
    valid: list[dict[str, Any]] = []
    for rev in reviewers:
        sid = str(rev.get("slot_id") or "")
        rev_slot = by_id.get(sid, {})
        rev_up = str(rev_slot.get("upstream_model") or "")
        rev_prov = canonical_provider_key(
            str(rev_slot.get("provider") or ""),
            slot_id=sid or None,
            endpoint_url=str(rev_slot.get("endpoint_url") or "") or None,
        )
        if distinct_model_family_check(
            {
                "drafter_provider": d_prov,
                "checker_provider": rev_prov,
                "drafter_model": drafter_up or drafter_id,
                "checker_model": rev_up or sid,
                "allow_same_family": allow_same_family,
            }
        ):
            continue
        rev["canonical_lineage"] = normalize_model_lineage(rev_up or None)
        rev["canonical_family"] = canonical_model_family(rev_up or None)
        valid.append(rev)
    return valid


def _admit_ready_slots(
    ready_clean: Sequence[str],
    by_id: Mapping[str, Mapping[str, Any]],
    admission: TelemetryAdmissionController,
) -> tuple[list[str], dict[str, AdmissionDecision], list[dict[str, Any]]]:
    """Filter ready slots through the live telemetry admission controller."""
    admitted: list[str] = []
    decisions: dict[str, AdmissionDecision] = {}
    skipped: list[dict[str, Any]] = []
    for sid in ready_clean:
        entry = by_id[sid]
        dec = admission.admit(entry, base_timeout_seconds=float(entry.get("timeout_seconds") or 60))
        decisions[sid] = dec
        if dec.admitted:
            admitted.append(sid)
        else:
            skipped.append(
                {
                    "slot_id": sid,
                    "reason": dec.reason,
                    "scope": dec.scope,
                    "remaining_seconds": dec.remaining_seconds,
                    "quota_source": dec.quota_source,
                }
            )
    return admitted, decisions, skipped


def select_pipeline_route(  # noqa: PLR0913
    *,
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    ready_slot_ids: Sequence[str],
    admission: TelemetryAdmissionController,
    harness_id: str = "dev",
    task_class: str = "standard",
    task_domain: str | None = None,
    stakes: str | None = None,
    feedback: Mapping[str, Any] | None = None,
    analytics_db_path: Path | str | None = None,
    calibration_path: Path | str | None = None,
    model_capabilities: Mapping[str, Any] | None = None,
    onboarding_profiles: Mapping[str, Any] | None = None,
    harnesses_catalog: Mapping[str, Any] | None = None,
    harnesses_catalog_path: Path | None = None,
    quota_state: Mapping[str, Any] | None = None,
    loaded_local_models: Collection[str] | None = None,
    allow_same_family: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Select an admitted drafter and canonical-lineage diverse reviewers from live telemetry."""
    moment = time.time() if now is None else float(now)
    by_id = {str(m["model_id"]): m for m in _extract_models(models_catalog)}
    ready_clean = [sid for sid in dict.fromkeys(ready_slot_ids) if sid in by_id]
    sla = resolve_task_class_sla(
        harness_id,
        task_class,
        harnesses_catalog=harnesses_catalog,
        harnesses_catalog_path=harnesses_catalog_path,
    )
    reviewer_pol = resolve_reviewer_policy(
        harness_id,
        stakes=stakes,
        harnesses_catalog=harnesses_catalog,
        harnesses_catalog_path=harnesses_catalog_path,
    )
    wh_path = resolve_readonly_telemetry_path(
        analytics_db_path,
        env_var=ANALYTICS_DB_PATH_ENV,
        default_path=DEFAULT_WAREHOUSE_PATH,
    )
    wh_raw = warehouse_signals(wh_path)
    cal_raw = load_calibrated_slot_weights(calibration_path)
    slot_signals = merge_empirical_slot_signals(
        feedback,
        models_by_id=by_id,
        warehouse=wh_raw,
        calibrated_weights=cal_raw,
    )
    admitted_ids, decisions, skipped = _admit_ready_slots(ready_clean, by_id, admission)
    base: dict[str, Any] = {
        "sla": sla,
        "reviewer_policy": reviewer_pol,
        "skipped_candidates": skipped,
        "warehouse_signals_loaded": bool(wh_raw),
        "calibrated_weights_loaded": bool(cal_raw),
        "catalogs_mutated": False,
    }
    if not admitted_ids:
        return {
            **base,
            "admitted": False,
            "drafter_slot_id": None,
            "drafter_lineage": None,
            "reviewers": [],
            "recommended_skills": [],
        }
    ranked, headroom = rank_slots_with_compute_cloud(
        admitted_ids,
        by_id,
        stats_by_slot=slot_signals,
        quota_state=quota_state,
        admission_snapshot=admission.snapshot(),
        sla_latency_ms=float(sla["latency_budget_ms"]),
        loaded_local_models=loaded_local_models,
    )
    drafter_id, lineage_alts = failover_cooling_lineage_host(
        ranked[0],
        ranked,
        by_id,
        headroom,
        sla_latency_ms=float(sla["latency_budget_ms"]),
    )
    drafter_up = str(by_id[drafter_id].get("upstream_model") or "").strip() or None
    reviewer_feedback = (
        {**(dict(feedback) if isinstance(feedback, Mapping) else {}), "slot_outcomes": slot_signals}
        if slot_signals
        else feedback
    )
    reviewers = select_cross_provider_reviewers(
        drafter_slot_id=drafter_id,
        models_catalog={"models": [by_id[sid] for sid in admitted_ids]},
        model_capabilities=model_capabilities,
        onboarding_profiles=onboarding_profiles,
        feedback=reviewer_feedback,
        quota_state=quota_state,
        ready_slot_ids=admitted_ids,
        count=int(reviewer_pol["reviewer_count"]),
        require_distinct_provider=bool(reviewer_pol["require_distinct_provider"]),
        require_distinct_pool=bool(reviewer_pol["require_distinct_pool"]),
        require_distinct_lineage=bool(reviewer_pol["require_distinct_lineage"]),
        require_distinct_family=not allow_same_family,
        allow_same_family=allow_same_family,
        drafter_upstream=drafter_up,
        task_domain=task_domain,
        loaded_local_models=loaded_local_models,
        now=moment,
    )
    valid_reviewers = _filter_diverse_reviewers(
        drafter_id, drafter_up, reviewers, by_id, allow_same_family=allow_same_family
    )
    dec = decisions[drafter_id]
    return {
        **base,
        "admitted": True,
        "drafter_slot_id": drafter_id,
        "drafter_lineage": normalize_model_lineage(drafter_up),
        "drafter_family": canonical_model_family(drafter_up),
        "drafter_decision": {
            "reason": dec.reason,
            "quota_source": dec.quota_source,
            "is_reprobe": dec.is_reprobe,
            "vram_resident": dec.vram_resident,
            "recommended_timeout_seconds": dec.recommended_timeout_seconds,
        },
        "ranked_candidates": ranked,
        "reviewers": valid_reviewers,
        "recommended_skills": recommended_skills_for_slot(drafter_id, feedback),
        "headroom_ratio": round(float(headroom.get(drafter_id, 1.0)), 4),
        "lineage_host_alternatives": lineage_alts,
    }


__all__ = ["load_warehouse_slot_signals", "resolve_task_class_sla", "select_pipeline_route"]
