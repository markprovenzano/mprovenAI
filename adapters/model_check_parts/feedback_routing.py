"""Empirical routing-feedback loader and dynamic candidate ranker for ``--auto-probe``."""

from __future__ import annotations

import json
import time
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from .model_lineage import is_same_model_lineage
from .routing_signals import (
    cooled_slot_ids,
    feedback_is_fresh,
    feedback_max_age_seconds,
    isolated_default_feedback_path,
    order_candidates,
)
from .vram_routing import (
    effective_expected_latency_ms,
    eligible_feedback_slot_ids,
    feedback_role_meta,
    recommended_skills_for_slot,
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
    loaded_local_models: Collection[str] | None = None,
    expected_batch_size: int = 1,
    now: float | None = None,
) -> list[str]:
    """Rank candidates by health, Pareto, domain pass rate, VRAM latency, and cooldowns."""
    clean = list(dict.fromkeys(str(cid).strip() for cid in candidate_ids if str(cid).strip()))
    if not clean:
        return clean
    moment = time.time() if now is None else float(now)
    active = _fresh_feedback(feedback, moment)
    cooled = (
        cooled_slot_ids(quota_state, models, moment) if isinstance(quota_state, Mapping) else set()
    )
    if active is None and not cooled and loaded_local_models is None:
        return clean
    return order_candidates(
        clean,
        active,
        cooled,
        task_domain,
        models=models,
        loaded_local_models=loaded_local_models,
        expected_batch_size=expected_batch_size,
    )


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
    if (
        auto_probe
        and drafter_slot_id is None
        and checker_slot_id is None
        and (loaded := load_routing_feedback(None, default_path=default_path)) is not None
    ):
        return _fresh_feedback(loaded, None)
    live_path = isolated_default_feedback_path(default_path)
    return (
        None
        if live_path is None
        else _fresh_feedback(load_routing_feedback(live_path, default_path=default_path), None)
    )


def _select_distinct_checker(
    drafter: str, ranked: Sequence[str], by_id: Mapping[str, Mapping[str, Any]]
) -> str:
    d_entry = by_id.get(drafter, {})
    d_prov = str(d_entry.get("provider") or "").strip().lower()
    d_up = str(d_entry.get("upstream_model") or "").strip() or None
    others = [c for c in ranked if c != drafter]
    if not others:
        return drafter

    def _diff_prov(cid: str) -> bool:
        return bool(
            d_prov and str(by_id.get(cid, {}).get("provider") or "").strip().lower() != d_prov
        )

    def _diff_lin(cid: str) -> bool:
        return not is_same_model_lineage(
            d_up, str(by_id.get(cid, {}).get("upstream_model") or "") or None
        )

    for pred in (lambda c: _diff_prov(c) and _diff_lin(c), _diff_lin, _diff_prov):
        if match := next((c for c in others if pred(c)), ""):
            return match
    return others[0]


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
    eligible, by_id = eligible_feedback_slot_ids(
        models_catalog, usage_snapshot, allowed_model_statuses
    )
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
    d_pin, c_pin = (drafter_slot_id or "").strip(), (checker_slot_id or "").strip()
    drafter = d_pin or ranked[0]
    other = _select_distinct_checker(drafter, ranked, by_id)
    checker = c_pin or (other if prefer_distinct_checker else ranked[0])
    meta = {
        "router_id": "empirical_feedback_router",
        "routing_feedback_applied": True,
        "feedback_ranked_candidates": ranked,
        "drafter": feedback_role_meta(drafter, bool(d_pin), by_id.get(drafter, {}), ranked),
        "checker": feedback_role_meta(checker, bool(c_pin), by_id.get(checker, {}), ranked),
    }
    return drafter, checker, meta


__all__ = [
    "DEFAULT_ROUTING_FEEDBACK_PATH",
    "effective_expected_latency_ms",
    "load_routing_feedback",
    "rank_candidates_with_feedback",
    "recommended_skills_for_slot",
    "resolve_feedback_for_run",
    "select_slots_with_feedback",
]
