"""Empirical routing-feedback loader and closed-loop dynamic candidate ranker."""

from __future__ import annotations

import json
import time
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.quota_parts.compute_cloud_rank import (
    build_feedback_selection_meta,
    has_closed_loop_signals,
    rerank_feedback_candidates,
)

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
    moment = time.time() if now is None else float(now)
    ok = isinstance(feedback, Mapping) and feedback_is_fresh(
        feedback, moment, feedback_max_age_seconds()
    )
    return dict(feedback) if ok and isinstance(feedback, Mapping) else None


def rank_candidates_with_feedback(  # noqa: PLR0913
    candidate_ids: Sequence[str],
    feedback: Mapping[str, Any] | None,
    *,
    quota_state: Mapping[str, Any] | None = None,
    models: Sequence[Mapping[str, Any]] | None = None,
    task_domain: str | None = None,
    loaded_local_models: Collection[str] | None = None,
    expected_batch_size: int = 1,
    analytics_db_path: Path | str | None = None,
    calibration_path: Path | str | None = None,
    now: float | None = None,
) -> list[str]:
    """Rank candidates by merged warehouse, calibration, health, VRAM latency, and headroom."""
    clean = list(dict.fromkeys(str(cid).strip() for cid in candidate_ids if str(cid).strip()))
    if not clean:
        return clean
    moment = time.time() if now is None else float(now)
    active = _fresh_feedback(feedback, moment)
    cooled = (
        cooled_slot_ids(quota_state, models, moment) if isinstance(quota_state, Mapping) else set()
    )
    ordered = (
        clean
        if (active is None and not cooled and loaded_local_models is None)
        else order_candidates(
            clean,
            active,
            cooled,
            task_domain,
            models=models,
            loaded_local_models=loaded_local_models,
            expected_batch_size=expected_batch_size,
        )
    )
    return rerank_feedback_candidates(
        ordered,
        models,
        active,
        quota_state,
        loaded_local_models=loaded_local_models,
        expected_batch_size=expected_batch_size,
        analytics_db_path=analytics_db_path,
        calibration_path=calibration_path,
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
    path = routing_feedback_path
    if (
        path is None
        and auto_probe
        and drafter_slot_id is None
        and checker_slot_id is None
        and (loaded := load_routing_feedback(None, default_path=default_path)) is not None
    ):
        return _fresh_feedback(loaded, None)
    if path is None:
        path = isolated_default_feedback_path(default_path)
    return (
        None if path is None else _fresh_feedback(load_routing_feedback(path, default_path), None)
    )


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
    loaded_local_models: Collection[str] | None = None,
    expected_batch_size: int = 1,
    analytics_db_path: Path | str | None = None,
    calibration_path: Path | str | None = None,
    now: float | None = None,
) -> tuple[str, str, dict[str, Any]] | None:
    """Select drafter and checker slots via closed-loop warehouse, calibration, and feedback."""
    if drafter_slot_id and checker_slot_id:
        return None
    eligible, by_id = eligible_feedback_slot_ids(
        models_catalog, usage_snapshot, allowed_model_statuses
    )
    active = _fresh_feedback(feedback, now)
    if active is None and not has_closed_loop_signals(
        by_id, analytics_db_path=analytics_db_path, calibration_path=calibration_path
    ):
        return None
    kw: dict[str, Any] = {
        "loaded_local_models": loaded_local_models,
        "expected_batch_size": expected_batch_size,
        "analytics_db_path": analytics_db_path,
        "calibration_path": calibration_path,
    }
    ranked = rank_candidates_with_feedback(
        eligible,
        active,
        quota_state=quota_state,
        models=list(by_id.values()),
        task_domain=task_domain,
        now=now,
        **kw,
    )
    if not ranked:
        return None
    return build_feedback_selection_meta(
        drafter_slot_id=drafter_slot_id,
        checker_slot_id=checker_slot_id,
        prefer_distinct_checker=prefer_distinct_checker,
        ranked=ranked,
        by_id=by_id,
        active=active,
        quota_state=quota_state,
        role_meta_fn=feedback_role_meta,
        **kw,
    )


__all__ = [
    "DEFAULT_ROUTING_FEEDBACK_PATH",
    "effective_expected_latency_ms",
    "load_routing_feedback",
    "rank_candidates_with_feedback",
    "recommended_skills_for_slot",
    "resolve_feedback_for_run",
    "select_slots_with_feedback",
]
