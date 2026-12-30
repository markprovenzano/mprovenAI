"""VRAM-aware effective latency and candidate ranking helpers for production routing."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.onboarding_parts.local_vram import is_model_loaded_in_vram
from adapters.quota_parts.buckets import is_loopback_endpoint
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import build_legacy_slot_alias_map


def _opt_pos_float(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, int | float) or float(val) <= 0.0:
        return None
    return float(val)


def effective_expected_latency_ms(
    slot_id: str,
    stats: Mapping[str, Any] | None,
    *,
    model_entry: Mapping[str, Any] | None = None,
    loaded_local_models: Collection[str] | None = None,
    expected_batch_size: int = 1,
) -> float:
    """Compute VRAM-aware expected latency: warm_p50 when resident, plus amortized cold load."""
    del slot_id
    st = stats if isinstance(stats, Mapping) else {}
    entry = model_entry if isinstance(model_entry, Mapping) else {}
    warm = (
        _opt_pos_float(st.get("warm_p50_ms"))
        or _opt_pos_float(st.get("median_latency_ms"))
        or _opt_pos_float(entry.get("latency_p95_ms"))
        or 1000.0
    )
    ep = str(entry.get("endpoint_url") or "").strip()
    is_local = (
        str(entry.get("privacy_tier") or "").strip() == "local_only"
        or bool(ep and is_loopback_endpoint(ep))
        or st.get("warm_p50_ms") is not None
        or st.get("cold_load_overhead_ms") is not None
    )
    if not is_local or loaded_local_models is None:
        return round(warm, 1)
    tag = str(st.get("upstream_model") or entry.get("upstream_model") or "").strip()
    if tag and is_model_loaded_in_vram(tag, loaded_local_models):
        return round(warm, 1)
    overhead = _opt_pos_float(st.get("cold_load_overhead_ms"))
    if overhead is None and (cold := _opt_pos_float(st.get("cold_load_p50_ms"))) is not None:
        overhead = max(0.0, cold - warm)
    if overhead is None or overhead <= 0.0:
        return round(warm, 1)
    return round(warm + overhead / float(max(1, int(expected_batch_size))), 1)


def _slot_quality(
    stats: Mapping[str, Any] | None,
    feedback: Mapping[str, Any] | None,
    sid: str,
    task_domain: str | None,
    domain_rate_fn: Any,
) -> float:
    raw_reqs = (
        stats.get("requests", stats.get("sample_count", 0)) if isinstance(stats, Mapping) else 0
    )
    reqs = (
        max(0, int(raw_reqs))
        if isinstance(raw_reqs, int | float) and not isinstance(raw_reqs, bool)
        else 0
    )
    raw_rate = stats.get("pass_rate") if isinstance(stats, Mapping) else None
    rate = (
        float(raw_rate)
        if isinstance(raw_rate, int | float) and not isinstance(raw_rate, bool)
        else (1.0 if reqs == 0 else 0.0)
    )
    dom = domain_rate_fn(feedback, sid, task_domain)
    return float(dom) if (task_domain and dom > 0.0) else rate


def order_candidates_with_vram(  # noqa: PLR0913
    candidate_ids: Sequence[str],
    *,
    slot_map: Mapping[str, Mapping[str, Any]],
    blocked: set[str],
    feedback: Mapping[str, Any] | None,
    task_domain: str | None,
    models: Sequence[Mapping[str, Any]] | None,
    loaded_local_models: Collection[str],
    expected_batch_size: int,
    health_tier_fn: Any,
    domain_rate_fn: Any,
) -> list[str]:
    """Rank candidates balancing empirical quality against VRAM-aware expected latency."""
    by_id = {
        str(m["model_id"]).strip(): m
        for m in (models or ())
        if isinstance(m, Mapping) and str(m.get("model_id") or "").strip()
    }

    def _vram_key(pair: tuple[int, str]) -> tuple[int, int, float, int]:
        idx, sid = pair
        stats = slot_map.get(sid)
        tier = health_tier_fn(stats) if isinstance(stats, Mapping) else 0
        quality = _slot_quality(stats, feedback, sid, task_domain, domain_rate_fn)
        eff_ms = effective_expected_latency_ms(
            sid,
            stats,
            model_entry=by_id.get(sid),
            loaded_local_models=loaded_local_models,
            expected_batch_size=expected_batch_size,
        )
        utility = round(0.75 * quality + 0.25 * (1.0 / (1.0 + eff_ms / 2000.0)), 6)
        return (int(sid in blocked), tier, -utility, idx)

    ordered = [sid for _, sid in sorted(enumerate(candidate_ids), key=_vram_key)]
    opened = [sid for sid in ordered if sid not in blocked]
    return opened or ordered


def vram_penalties_for_reviewers(
    drafter_slot_id: str,
    candidate_ids: Sequence[str],
    models_by_id: Mapping[str, Mapping[str, Any]],
    *,
    loaded_local_models: Collection[str] | None,
    feedback: Mapping[str, Any] | None = None,
) -> dict[str, float]:
    """Compute per-reviewer VRAM eviction penalties when live residency info is available."""
    if loaded_local_models is None or drafter_slot_id not in models_by_id:
        return {}
    from adapters.eval_parts.checker_scoring import (  # noqa: PLC0415
        estimate_vram_eviction_penalty_ms,
    )
    from adapters.model_check_parts.routing_signals import index_feedback_slots  # noqa: PLC0415

    slot_map, d_entry = index_feedback_slots(feedback), models_by_id[drafter_slot_id]
    d_ep = str(d_entry.get("endpoint_url") or "").strip() or None
    d_up = str(d_entry.get("upstream_model") or "").strip() or None
    return {
        sid: estimate_vram_eviction_penalty_ms(
            drafter_slot_id=drafter_slot_id,
            candidate_slot_id=sid,
            drafter_endpoint=d_ep,
            candidate_endpoint=str(models_by_id[sid].get("endpoint_url") or "").strip() or None,
            drafter_upstream=d_up,
            candidate_upstream=str(models_by_id[sid].get("upstream_model") or "").strip() or None,
            loaded_local_models=loaded_local_models,
            slot_map=slot_map,
        )
        for sid in candidate_ids
        if sid in models_by_id
    }


_DEFAULT_MAX_SKILL_FP_RATE = 0.25


def _skill_list_from_row(row: Mapping[str, Any]) -> list[str]:
    skills: list[str] = []
    for key in ("recommended_skill_ids", "skill_ids"):
        raw = row.get(key)
        if isinstance(raw, Sequence) and not isinstance(raw, str | bytes):
            skills.extend(str(s).strip() for s in raw if str(s).strip())
    if single := str(row.get("skill_id") or "").strip():
        skills.append(single)
    return list(dict.fromkeys(skills))


def _classify_skill_row(row: Mapping[str, Any], fp_ceiling: float) -> tuple[bool, bool]:
    status = str(row.get("binding_status") or "").strip()
    delta = row.get("skill_lift_delta")
    delta_f = (
        float(delta) if isinstance(delta, int | float) and not isinstance(delta, bool) else 0.0
    )
    fp_raw = row.get("skill_assisted_false_positive_rate", row.get("false_positive_rate"))
    fp_f = (
        float(fp_raw) if isinstance(fp_raw, int | float) and not isinstance(fp_raw, bool) else 0.0
    )
    regressed = (
        status == "needs_skill_calibration"
        or bool(row.get("needs_skill_calibration"))
        or delta_f < 0.0
        or fp_f > fp_ceiling
    )
    positive = (status == "recommended_with_skills" or delta_f > 0.0) and fp_f <= fp_ceiling
    return positive, regressed


def _iter_slot_skill_rows(feedback: Mapping[str, Any], sid: str) -> list[Mapping[str, Any]]:
    matched: list[Mapping[str, Any]] = []
    for section in ("recommended_skill_bindings", "skill_lift_profiles"):
        rows = feedback.get(section)
        if isinstance(rows, Sequence) and not isinstance(rows, str | bytes):
            matched.extend(
                row
                for row in rows
                if isinstance(row, Mapping) and str(row.get("slot_id") or "").strip() == sid
            )
    return matched


def recommended_skills_for_slot(
    slot_id: str,
    feedback: Mapping[str, Any] | None,
    *,
    max_false_positive_rate: float = _DEFAULT_MAX_SKILL_FP_RATE,
) -> list[str]:
    """Return skills with empirically positive lift and healthy FP bounds for ``slot_id``."""
    sid = slot_id.strip()
    if not sid or not isinstance(feedback, Mapping):
        return []
    fp_ceiling = max(0.0, float(max_false_positive_rate))
    recommended: list[str] = []
    regressed: set[str] = set()
    for row in _iter_slot_skill_rows(feedback, sid):
        skills = _skill_list_from_row(row)
        if not skills:
            continue
        positive, is_regressed = _classify_skill_row(row, fp_ceiling)
        if is_regressed:
            regressed.update(skills)
        elif positive:
            recommended.extend(sk for sk in skills if sk not in recommended)
    return [sk for sk in recommended if sk not in regressed]


def _healthy_set(usage: Mapping[str, Any] | None) -> set[str] | None:
    raw = usage.get("models") if isinstance(usage, Mapping) else None
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return None
    return {
        str(u["model_id"]).strip()
        for u in raw
        if isinstance(u, Mapping) and str(u.get("health_status") or "") == "healthy"
    }


def eligible_feedback_slot_ids(
    catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    usage: Mapping[str, Any] | None,
    allowed: Collection[str],
) -> tuple[list[str], dict[str, Mapping[str, Any]]]:
    """Return eligible catalog slot IDs and an indexed model-entry map."""
    raw = catalog.get("models", []) if isinstance(catalog, Mapping) else catalog
    seq = raw if isinstance(raw, Sequence) and not isinstance(raw, str | bytes) else ()
    by_id = {
        str(e["model_id"]).strip(): e
        for e in seq
        if isinstance(e, Mapping) and str(e.get("model_id") or "").strip()
    }
    healthy = _healthy_set(usage)
    return [
        mid
        for mid, entry in by_id.items()
        if str(entry.get("status", "planned")).strip() in allowed
        and (healthy is None or mid in healthy)
    ], by_id


def feedback_role_meta(
    sid: str, pinned: bool, entry: Mapping[str, Any], ranked: list[str]
) -> dict[str, Any]:
    """Build compact empirical router selection metadata for one chosen slot."""
    return {
        "model_id": sid,
        "selection_mode": "explicit" if pinned else "feedback_routed",
        "router_id": "empirical_feedback_router",
        "matched_rule_id": "routing_feedback_rank",
        "delegation_tier": entry.get("delegation_tier"),
        "fallback_chain_candidates": ranked,
    }


def resolve_routing_slot_aliases(
    models: Sequence[Mapping[str, Any]] | None = None,
    alias_map: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build ``{legacy_slot_id: canonical_model_id}`` for feedback and cooldown lookups."""
    if isinstance(alias_map, Mapping):
        return {str(k).strip(): str(v).strip() for k, v in alias_map.items() if str(k).strip()}
    if models is not None:
        return build_legacy_slot_alias_map(models)
    payload, err = load_catalog_payload(Path("catalogs/models.json"))
    return build_legacy_slot_alias_map(payload) if err is None and payload is not None else {}


def legacy_ids_for_model(model: Mapping[str, Any]) -> list[str]:
    """Return stripped ``legacy_slot_ids`` declared on one model catalog entry."""
    raw = model.get("legacy_slot_ids")
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [str(x).strip() for x in raw if str(x).strip()]


def domain_rate_with_aliases(
    feedback: Mapping[str, Any] | None,
    slot_id: str,
    domain: str | None,
    aliases: Mapping[str, str] | None = None,
) -> float:
    """Resolve per-domain pass rate for ``slot_id``, checking legacy aliases when absent."""
    if not domain or not isinstance(feedback, Mapping):
        return 0.0
    scores = feedback.get("domain_scores")
    if not isinstance(scores, Mapping):
        return 0.0
    slot = scores.get(slot_id)
    if not isinstance(slot, Mapping) and isinstance(aliases, Mapping):
        for legacy_id, canon_id in aliases.items():
            if canon_id == slot_id and isinstance(scores.get(legacy_id), Mapping):
                slot = scores[legacy_id]
                break
    row = slot.get(domain) if isinstance(slot, Mapping) else None
    if not isinstance(row, Mapping):
        return 0.0
    raw = row.get("pass_rate")
    return float(raw) if isinstance(raw, int | float) and not isinstance(raw, bool) else 0.0


__all__ = [
    "domain_rate_with_aliases",
    "effective_expected_latency_ms",
    "eligible_feedback_slot_ids",
    "feedback_role_meta",
    "legacy_ids_for_model",
    "order_candidates_with_vram",
    "recommended_skills_for_slot",
    "resolve_routing_slot_aliases",
    "vram_penalties_for_reviewers",
]
