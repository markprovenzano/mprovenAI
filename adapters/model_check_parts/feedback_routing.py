"""Empirical routing-feedback loader and dynamic candidate ranker for ``--auto-probe``."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

DEFAULT_ROUTING_FEEDBACK_PATH = Path("ledger/routing_feedback.json")
RELIABLE_PASS_RATE_FLOOR = 0.85


def _num_int(val: Any) -> int:
    return max(0, int(val)) if isinstance(val, int | float) and not isinstance(val, bool) else 0


def _num_float(val: Any, default: float) -> float:
    return float(val) if isinstance(val, int | float) and not isinstance(val, bool) else default


def load_routing_feedback(
    feedback_path: Path | str | None = None, default_path: Path = DEFAULT_ROUTING_FEEDBACK_PATH
) -> dict[str, Any] | None:
    """Load an empirical routing-feedback JSON snapshot when present and valid."""
    target = Path(feedback_path) if feedback_path is not None else Path(default_path)
    if not target.is_file():
        return None
    try:
        parsed = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    ok = isinstance(parsed, Mapping) and ("slot_outcomes" in parsed or "observed_usage" in parsed)
    return dict(parsed) if ok else None


def _merge_usage(merged: dict[str, dict[str, Any]], raw_models: Any) -> None:
    if not isinstance(raw_models, Sequence) or isinstance(raw_models, str | bytes):
        return
    for entry in raw_models:
        mid = str(entry.get("model_id") or "").strip() if isinstance(entry, Mapping) else ""
        if mid:
            cur = merged.setdefault(mid, {})
            cur.update({k: v for k, v in entry.items() if k not in cur or k == "requests"})


def _index_feedback_slots(feedback: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {
        str(k).strip(): dict(v)
        for k, v in (feedback.get("slot_outcomes") or {}).items()
        if isinstance(v, Mapping) and str(k).strip()
    }
    usage = feedback.get("observed_usage")
    _merge_usage(merged, usage.get("models") if isinstance(usage, Mapping) else None)
    return merged


def _slot_health_tier(stats: Mapping[str, Any]) -> int:
    """Map slot health into rank tier: 0=healthy, 1=rate_limited/degraded, 2=billing_required."""
    health = str(stats.get("health_status") or "healthy").strip().lower()
    reason = str(stats.get("failure_reason") or "").strip().lower()
    billing = (
        "billing_required" in {health, reason}
        or bool(stats.get("billing_required"))
        or _num_int(stats.get("billing_required_hits")) > 0
    )
    if billing:
        return 2
    degraded = (
        health in {"rate_limited", "degraded", "unavailable"}
        or bool(stats.get("rate_limited"))
        or _num_int(stats.get("rate_limit_hits")) > 0
    )
    return 1 if degraded else 0


def rank_candidates_with_feedback(
    candidate_ids: Sequence[str], feedback: Mapping[str, Any] | None
) -> list[str]:
    """Rank active candidates: healthy first, higher pass rate and lower requests prioritized."""
    clean = list(dict.fromkeys(str(cid).strip() for cid in candidate_ids if str(cid).strip()))
    if not clean or not isinstance(feedback, Mapping):
        return clean
    slot_map = _index_feedback_slots(feedback)

    def _sort_key(pair: tuple[int, str]) -> tuple[int, int, int, float, int]:
        idx, slot_id = pair
        stats = slot_map.get(slot_id)
        if not stats:
            return (0, 0, 0, -1.0, idx)
        tier = _slot_health_tier(stats)
        reqs = _num_int(stats.get("requests", stats.get("sample_count", 0)))
        rate = _num_float(stats.get("pass_rate"), 1.0 if reqs == 0 else 0.0)
        return (tier, 0 if rate >= RELIABLE_PASS_RATE_FLOOR else 1, reqs, -rate, idx)

    return [slot_id for _, slot_id in sorted(enumerate(clean), key=_sort_key)]


def resolve_feedback_for_run(  # noqa: PLR0913
    *,
    routing_feedback: Mapping[str, Any] | None = None,
    routing_feedback_path: Path | str | None = None,
    auto_probe: bool = False,
    drafter_slot_id: str | None = None,
    checker_slot_id: str | None = None,
    default_path: Path = DEFAULT_ROUTING_FEEDBACK_PATH,
) -> dict[str, Any] | None:
    """Resolve explicit or auto-loaded routing feedback when dynamic selection applies."""
    if drafter_slot_id is not None and checker_slot_id is not None:
        return None
    if isinstance(routing_feedback, Mapping):
        return dict(routing_feedback)
    if routing_feedback_path is not None:
        return load_routing_feedback(routing_feedback_path, default_path=default_path)
    if auto_probe and drafter_slot_id is None and checker_slot_id is None:
        return load_routing_feedback(None, default_path=default_path)
    return None


def _healthy_set(usage: Mapping[str, Any] | None) -> set[str] | None:
    raw = usage.get("models") if isinstance(usage, Mapping) else None
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return None
    return {
        str(u["model_id"]).strip()
        for u in raw
        if isinstance(u, Mapping) and str(u.get("health_status") or "") == "healthy"
    }


def _eligible_ids(
    catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    usage: Mapping[str, Any] | None,
    allowed: Collection[str],
) -> tuple[list[str], dict[str, Mapping[str, Any]]]:
    raw = catalog.get("models", []) if isinstance(catalog, Mapping) else catalog
    seq = raw if isinstance(raw, Sequence) and not isinstance(raw, str | bytes) else ()
    by_id = {
        str(e["model_id"]).strip(): e
        for e in seq
        if isinstance(e, Mapping) and str(e.get("model_id") or "").strip()
    }
    healthy = _healthy_set(usage)
    eligible = [
        mid
        for mid, entry in by_id.items()
        if str(entry.get("status", "planned")).strip() in allowed
        and (healthy is None or mid in healthy)
    ]
    return eligible, by_id


def _role_meta(
    sid: str, pinned: bool, entry: Mapping[str, Any], ranked: list[str]
) -> dict[str, Any]:
    return {
        "model_id": sid,
        "selection_mode": "explicit" if pinned else "feedback_routed",
        "router_id": "empirical_feedback_router",
        "matched_rule_id": "routing_feedback_rank",
        "delegation_tier": entry.get("delegation_tier"),
        "fallback_chain_candidates": ranked,
    }


def select_slots_with_feedback(  # noqa: PLR0913
    *,
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    usage_snapshot: Mapping[str, Any] | None,
    feedback: Mapping[str, Any] | None,
    drafter_slot_id: str | None = None,
    checker_slot_id: str | None = None,
    allowed_model_statuses: Collection[str] = ("active", "planned"),
    prefer_distinct_checker: bool = True,
) -> tuple[str, str, dict[str, Any]] | None:
    """Select drafter and checker slots via empirical feedback ranking when unpinned."""
    if not isinstance(feedback, Mapping) or (drafter_slot_id and checker_slot_id):
        return None
    eligible, by_id = _eligible_ids(models_catalog, usage_snapshot, allowed_model_statuses)
    ranked = rank_candidates_with_feedback(eligible, feedback)
    if not ranked:
        return None
    d_pin = (drafter_slot_id or "").strip()
    c_pin = (checker_slot_id or "").strip()
    drafter = d_pin or ranked[0]
    other = next((c for c in ranked if c != drafter), drafter)
    checker = c_pin or (other if prefer_distinct_checker else ranked[0])
    meta = {
        "router_id": "empirical_feedback_router",
        "routing_feedback_applied": True,
        "feedback_ranked_candidates": ranked,
        "drafter": _role_meta(drafter, bool(d_pin), by_id.get(drafter, {}), ranked),
        "checker": _role_meta(checker, bool(c_pin), by_id.get(checker, {}), ranked),
    }
    return drafter, checker, meta
