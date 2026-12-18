"""Dynamic slot order from the Pareto and quota-aware router."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.model_check_parts.slot_resolution import resolve_slots_with_optional_feedback

SELECTABLE_STATUSES = ("active", "planned")
_TRIAGE_GOAL = {"complexity": "standard", "task_domain": "catalog_curation"}


def choose_slots(  # noqa: PLR0913
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    routers_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    *,
    feedback: Mapping[str, Any] | None = None,
    quota_state: Mapping[str, Any] | None = None,
    quota_state_path: Path | None = None,
    routing_feedback_path: Path | None = None,
    now: float | None = None,
) -> tuple[str, str, tuple[str, ...]]:
    """Return ``(drafter_id, checker_id, ranked_ids)`` for healthy selectable slots."""
    try:
        drafter, checker, meta = resolve_slots_with_optional_feedback(
            drafter_slot_id=None,
            checker_slot_id=None,
            models_catalog=models_catalog,
            routers_catalog=routers_catalog,
            usage_snapshot=None,
            feedback=feedback,
            prefer_distinct_checker=True,
            resolver_kwargs={
                "allowed_model_statuses": SELECTABLE_STATUSES,
                "goal": dict(_TRIAGE_GOAL),
            },
            quota_state=quota_state,
            quota_state_path=quota_state_path,
            routing_feedback_path=routing_feedback_path,
            task_domain="catalog_curation",
            now=now,
        )
    except (ValueError, KeyError, TypeError):
        return "", "", ()
    return drafter, checker, _ordered_ids(drafter, checker, meta)


def _ordered_ids(drafter: str, checker: str, meta: Mapping[str, Any]) -> tuple[str, ...]:
    """Place the routed drafter first, then feedback and fallback candidates."""
    ranked = meta.get("feedback_ranked_candidates")
    drafter_meta = meta.get("drafter")
    fallback: Any = []
    if isinstance(drafter_meta, Mapping):
        fallback = drafter_meta.get("fallback_chain_candidates")
    ordered: list[str] = []
    pools: tuple[Any, ...] = (
        [drafter],
        ranked if isinstance(ranked, list) else [],
        fallback if isinstance(fallback, list) else [],
        [checker],
    )
    for pool in pools:
        for item in pool:
            slot_id = str(item).strip()
            if slot_id and slot_id not in ordered:
                ordered.append(slot_id)
    return tuple(ordered)
