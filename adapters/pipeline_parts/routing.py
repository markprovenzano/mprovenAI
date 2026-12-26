"""Strictly dynamic, data-driven route and admission selection for SYS-001."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.model_check_parts.constants import DEFAULT_HARNESSES_CATALOG_PATH
from adapters.model_check_parts.model_lineage import normalize_model_lineage
from adapters.model_check_parts.reviewer_routing import (
    resolve_reviewer_policy,
    select_cross_provider_reviewers,
)
from adapters.model_check_parts.routing_signals import index_feedback_slots
from adapters.model_check_parts.vram_routing import (
    effective_expected_latency_ms,
    recommended_skills_for_slot,
)
from adapters.quota_parts.admission import AdmissionDecision, TelemetryAdmissionController
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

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
    if analytics_db_path is None:
        return {}
    path = Path(analytics_db_path)
    if not path.is_file():
        return {}
    query = (
        "SELECT slot_id, upstream_model, canonical_lineage, capability_runs, "
        "pass_rate, warm_p50_ms, cold_load_p50_ms "
        "FROM v_model_behavior_dossier"
    )
    rows: dict[str, dict[str, Any]] = {}
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        try:
            for sid, up, lin, cap_runs, pr, warm_ms, cold_ms in conn.execute(query):
                key = str(sid or "").strip()
                if not key or key in rows:
                    continue
                rows[key] = {
                    "model_id": key,
                    "upstream_model": up,
                    "canonical_lineage": lin,
                    "capability_runs": int(cap_runs or 0),
                    "sample_count": int(cap_runs or 0),
                    "pass_rate": float(pr) if pr is not None else 0.0,
                    "warm_p50_ms": float(warm_ms) if warm_ms is not None else None,
                    "cold_load_p50_ms": float(cold_ms) if cold_ms is not None else None,
                }
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    return rows


def _merged_slot_signals(
    feedback: Mapping[str, Any] | None,
    warehouse_signals: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    merged = index_feedback_slots(feedback)
    for sid, row in warehouse_signals.items():
        cur = merged.setdefault(sid, {})
        for key, val in row.items():
            if val is not None and (key not in cur or cur.get(key) is None):
                cur[key] = val
    return merged


def _estimated_call_cost_usd(entry: Mapping[str, Any], stats: Mapping[str, Any] | None) -> float:
    if isinstance(stats, Mapping):
        raw = stats.get("estimated_cost_usd")
        if isinstance(raw, int | float) and not isinstance(raw, bool) and float(raw) >= 0:
            return float(raw)
    cin = float(entry.get("cost_per_1m_input") or 0.0)
    cout = float(entry.get("cost_per_1m_output") or 0.0)
    return round((cin + cout) * 0.002, 6)


def _domain_pass_rate(
    feedback: Mapping[str, Any] | None, slot_id: str, domain: str | None
) -> float | None:
    if not domain or not isinstance(feedback, Mapping):
        return None
    scores = feedback.get("domain_scores")
    slot = scores.get(slot_id) if isinstance(scores, Mapping) else None
    row = slot.get(domain) if isinstance(slot, Mapping) else None
    if not isinstance(row, Mapping):
        return None
    raw = row.get("pass_rate")
    return float(raw) if isinstance(raw, int | float) and not isinstance(raw, bool) else None


def _quality_prior(st: Mapping[str, Any], dom_rate: float | None) -> float:
    """Resolve empirical quality rate for a candidate slot."""
    if dom_rate is not None:
        return dom_rate
    samples = int(st.get("capability_runs", st.get("sample_count", 0)) or 0)
    raw_pr = st.get("pass_rate")
    if isinstance(raw_pr, int | float) and not isinstance(raw_pr, bool) and samples > 0:
        return float(raw_pr)
    return 0.75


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


def _candidate_score_key(  # noqa: PLR0913
    slot_id: str,
    entry: Mapping[str, Any],
    *,
    stats: Mapping[str, Any] | None,
    feedback: Mapping[str, Any] | None,
    task_domain: str | None,
    sla: Mapping[str, Any],
    loaded_local_models: Collection[str] | None,
    admission: TelemetryAdmissionController,
    index: int,
) -> tuple[Any, ...]:
    """Score one admitted candidate purely from empirical quality, SLA fit, VRAM, and cost."""
    st = stats if isinstance(stats, Mapping) else {}
    health = str(st.get("health_status") or "healthy").strip().lower()
    health_rank = {"healthy": 0, "quarantined": 2}.get(health, 1)
    quality = _quality_prior(st, _domain_pass_rate(feedback, slot_id, task_domain))
    eff_ms = effective_expected_latency_ms(
        slot_id, st, model_entry=entry, loaded_local_models=loaded_local_models
    )
    est_cost = _estimated_call_cost_usd(entry, st)
    sla_misses = (
        int(eff_ms > float(sla["latency_budget_ms"]))
        + int(est_cost > float(sla["max_cost_usd"]))
        + int(quality < float(sla["min_pass_rate"]))
    )
    frontier = (
        set(feedback.get("pareto_frontier") or ()) if isinstance(feedback, Mapping) else set()
    )
    timeout_degraded = (
        admission.rolling.timeout_rate(slot_id) >= admission.policy.timeout_rate_degrade_threshold
    )
    return (
        health_rank,
        sla_misses,
        timeout_degraded,
        0 if slot_id in frontier else 1,
        round(-quality, 4),
        round(eff_ms, 1),
        round(est_cost, 6),
        index,
    )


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
    model_capabilities: Mapping[str, Any] | None = None,
    onboarding_profiles: Mapping[str, Any] | None = None,
    harnesses_catalog: Mapping[str, Any] | None = None,
    harnesses_catalog_path: Path | None = None,
    quota_state: Mapping[str, Any] | None = None,
    loaded_local_models: Collection[str] | None = None,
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
    warehouse_signals = load_warehouse_slot_signals(analytics_db_path)
    slot_signals = _merged_slot_signals(feedback, warehouse_signals)
    admitted_ids, decisions, skipped = _admit_ready_slots(ready_clean, by_id, admission)
    base: dict[str, Any] = {
        "sla": sla,
        "reviewer_policy": reviewer_pol,
        "skipped_candidates": skipped,
        "warehouse_signals_loaded": bool(warehouse_signals),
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
    ranked = [
        sid
        for _i, sid in sorted(
            enumerate(admitted_ids),
            key=lambda p: _candidate_score_key(
                p[1],
                by_id[p[1]],
                stats=slot_signals.get(p[1]),
                feedback=feedback,
                task_domain=task_domain,
                sla=sla,
                loaded_local_models=loaded_local_models,
                admission=admission,
                index=p[0],
            ),
        )
    ]
    drafter_id = ranked[0]
    drafter_up = str(by_id[drafter_id].get("upstream_model") or "").strip() or None
    reviewers = select_cross_provider_reviewers(
        drafter_slot_id=drafter_id,
        models_catalog={"models": [by_id[sid] for sid in admitted_ids]},
        model_capabilities=model_capabilities,
        onboarding_profiles=onboarding_profiles,
        feedback=feedback,
        quota_state=quota_state,
        ready_slot_ids=admitted_ids,
        count=int(reviewer_pol["reviewer_count"]),
        require_distinct_provider=bool(reviewer_pol["require_distinct_provider"]),
        require_distinct_pool=bool(reviewer_pol["require_distinct_pool"]),
        require_distinct_lineage=bool(reviewer_pol["require_distinct_lineage"]),
        drafter_upstream=drafter_up,
        task_domain=task_domain,
        loaded_local_models=loaded_local_models,
        now=moment,
    )
    for rev in reviewers:
        rev_up = str(by_id.get(str(rev.get("slot_id") or ""), {}).get("upstream_model") or "")
        rev["canonical_lineage"] = normalize_model_lineage(rev_up or None)
    dec = decisions[drafter_id]
    return {
        **base,
        "admitted": True,
        "drafter_slot_id": drafter_id,
        "drafter_lineage": normalize_model_lineage(drafter_up),
        "drafter_decision": {
            "reason": dec.reason,
            "quota_source": dec.quota_source,
            "is_reprobe": dec.is_reprobe,
            "vram_resident": dec.vram_resident,
            "recommended_timeout_seconds": dec.recommended_timeout_seconds,
        },
        "ranked_candidates": ranked,
        "reviewers": reviewers,
        "recommended_skills": recommended_skills_for_slot(drafter_id, feedback),
    }


__all__ = ["load_warehouse_slot_signals", "resolve_task_class_sla", "select_pipeline_route"]
