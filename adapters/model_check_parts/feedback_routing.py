"""Empirical routing-feedback loader and dynamic candidate ranker for ``--auto-probe``."""

from __future__ import annotations

import json
import time
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from .routing_signals import (
    cooled_slot_ids,
    feedback_is_fresh,
    feedback_max_age_seconds,
    isolated_default_feedback_path,
    order_candidates,
)

DEFAULT_ROUTING_FEEDBACK_PATH = Path("ledger/routing_feedback.json")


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


def _fresh_feedback(feedback: Mapping[str, Any] | None, now: float | None) -> dict[str, Any] | None:
    if not isinstance(feedback, Mapping):
        return None
    moment = time.time() if now is None else float(now)
    if not feedback_is_fresh(feedback, moment, feedback_max_age_seconds()):
        return None
    return dict(feedback)


def rank_candidates_with_feedback(  # noqa: PLR0913
    candidate_ids: Sequence[str],
    feedback: Mapping[str, Any] | None,
    *,
    quota_state: Mapping[str, Any] | None = None,
    models: Sequence[Mapping[str, Any]] | None = None,
    task_domain: str | None = None,
    now: float | None = None,
) -> list[str]:
    """Rank candidates by health, Pareto, domain pass rate, and open quota cooldowns."""
    clean = list(dict.fromkeys(str(cid).strip() for cid in candidate_ids if str(cid).strip()))
    if not clean:
        return clean
    moment = time.time() if now is None else float(now)
    active = _fresh_feedback(feedback, moment)
    cooled = (
        cooled_slot_ids(quota_state, models, moment) if isinstance(quota_state, Mapping) else set()
    )
    if active is None and not cooled:
        return clean
    return order_candidates(clean, active, cooled, task_domain)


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
        return _fresh_feedback(routing_feedback, None)
    if routing_feedback_path is not None:
        return _fresh_feedback(
            load_routing_feedback(routing_feedback_path, default_path=default_path), None
        )
    if auto_probe and drafter_slot_id is None and checker_slot_id is None:
        loaded = load_routing_feedback(None, default_path=default_path)
        if loaded is not None:
            return _fresh_feedback(loaded, None)
    live_path = isolated_default_feedback_path(default_path)
    if live_path is None:
        return None
    return _fresh_feedback(load_routing_feedback(live_path, default_path=default_path), None)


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
    quota_state: Mapping[str, Any] | None = None,
    task_domain: str | None = None,
    now: float | None = None,
) -> tuple[str, str, dict[str, Any]] | None:
    """Select drafter and checker slots via empirical feedback ranking when unpinned."""
    if drafter_slot_id and checker_slot_id:
        return None
    active = _fresh_feedback(feedback, now)
    if active is None:
        return None
    eligible, by_id = _eligible_ids(models_catalog, usage_snapshot, allowed_model_statuses)
    ranked = rank_candidates_with_feedback(
        eligible,
        active,
        quota_state=quota_state,
        models=list(by_id.values()),
        task_domain=task_domain,
        now=now,
    )
    if not ranked:
        return None
    d_pin = (drafter_slot_id or "").strip()
    c_pin = (checker_slot_id or "").strip()
    drafter = d_pin or ranked[0]
    d_prov = str(by_id.get(drafter, {}).get("provider") or "").strip().lower()
    cross = next(
        (
            c
            for c in ranked
            if c != drafter
            and d_prov
            and str(by_id.get(c, {}).get("provider") or "").strip().lower() != d_prov
        ),
        "",
    )
    other = cross or next((c for c in ranked if c != drafter), drafter)
    checker = c_pin or (other if prefer_distinct_checker else ranked[0])
    meta = {
        "router_id": "empirical_feedback_router",
        "routing_feedback_applied": True,
        "feedback_ranked_candidates": ranked,
        "drafter": _role_meta(drafter, bool(d_pin), by_id.get(drafter, {}), ranked),
        "checker": _role_meta(checker, bool(c_pin), by_id.get(checker, {}), ranked),
    }
    return drafter, checker, meta
