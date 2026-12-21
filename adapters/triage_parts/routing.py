"""Dynamic slot order and cross-provider reviewer panel from Pareto and quota signals."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.model_check_parts.feedback_routing import load_routing_feedback
from adapters.model_check_parts.reviewer_routing import (
    filter_runnable_models_catalog,
    model_provider_identity,
    resolve_reviewer_policy,
    select_cross_provider_reviewers,
)
from adapters.model_check_parts.routing_signals import feedback_document, quota_document
from adapters.model_check_parts.slot_resolution import resolve_slots_with_optional_feedback

SELECTABLE_STATUSES = ("active", "planned")
_TRIAGE_GOAL = {"complexity": "standard", "task_domain": "catalog_curation"}
_MAX_FAILOVER_REVIEWERS = 6


def choose_slots(  # noqa: PLR0913
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    routers_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    *,
    feedback: Mapping[str, Any] | None = None,
    quota_state: Mapping[str, Any] | None = None,
    quota_state_path: Path | None = None,
    routing_feedback_path: Path | None = None,
    usage_snapshot: Mapping[str, Any] | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    now: float | None = None,
) -> tuple[str, str, tuple[str, ...]]:
    """Return ``(drafter_id, checker_id, ranked_ids)`` for healthy runnable selectable slots."""
    runnable_catalog = filter_runnable_models_catalog(
        models_catalog,
        allowed_model_statuses=SELECTABLE_STATUSES,
        onboarding_profiles=onboarding_profiles,
    )
    try:
        drafter, checker, meta = resolve_slots_with_optional_feedback(
            drafter_slot_id=None,
            checker_slot_id=None,
            models_catalog=runnable_catalog,
            routers_catalog=routers_catalog,
            usage_snapshot=usage_snapshot,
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


def choose_triage_panel(  # noqa: PLR0913
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    routers_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    *,
    model_capabilities: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    harnesses_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    harnesses_catalog_path: Path | None = None,
    harness_id: str = "dev",
    stakes: str | None = None,
    feedback: Mapping[str, Any] | None = None,
    quota_state: Mapping[str, Any] | None = None,
    quota_state_path: Path | None = None,
    routing_feedback_path: Path | None = None,
    usage_snapshot: Mapping[str, Any] | None = None,
    ready_slot_ids: Collection[str] | None = None,
    drafter_slot_id: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Select ranked slots and a cross-provider reviewer panel honoring harness stakes."""
    policy = resolve_reviewer_policy(
        harness_id,
        stakes=stakes,
        harnesses_catalog=harnesses_catalog,
        harnesses_catalog_path=harnesses_catalog_path,
    )
    drafter, _checker, ranked = choose_slots(
        models_catalog,
        routers_catalog,
        feedback=feedback,
        quota_state=quota_state,
        quota_state_path=quota_state_path,
        routing_feedback_path=routing_feedback_path,
        usage_snapshot=usage_snapshot,
        onboarding_profiles=onboarding_profiles,
        now=now,
    )
    active_drafter = (drafter_slot_id or "").strip() or drafter
    live_quota = quota_document(quota_state, quota_state_path)
    live_feedback = feedback_document(feedback, routing_feedback_path, load_routing_feedback)
    reviewer_count = max(1, int(policy["reviewer_count"]))
    all_reviewers = select_cross_provider_reviewers(
        drafter_slot_id=active_drafter,
        models_catalog=models_catalog,
        model_capabilities=model_capabilities,
        onboarding_profiles=onboarding_profiles,
        feedback=live_feedback,
        quota_state=live_quota,
        usage_snapshot=usage_snapshot,
        ready_slot_ids=ready_slot_ids,
        allowed_model_statuses=SELECTABLE_STATUSES,
        count=max(reviewer_count, _MAX_FAILOVER_REVIEWERS),
        require_distinct_provider=bool(policy["require_distinct_provider"]),
        require_distinct_pool=bool(policy["require_distinct_pool"]),
        task_domain="catalog_curation",
        now=now,
    )
    raw_models = (
        models_catalog.get("models", [])
        if isinstance(models_catalog, Mapping)
        else list(models_catalog)
    )
    provider_by_slot = {
        str(m["model_id"]).strip(): model_provider_identity(m)
        for m in raw_models
        if isinstance(m, Mapping) and str(m.get("model_id") or "").strip()
    }
    return {
        "drafter_slot_id": active_drafter,
        "ranked_slots": ranked,
        "reviewers": all_reviewers[:reviewer_count],
        "fallback_reviewers": all_reviewers[reviewer_count:],
        "provider_by_slot": provider_by_slot,
        "policy": policy,
    }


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
