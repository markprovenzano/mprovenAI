"""Catalog-driven dynamic drafter and checker slot resolution.

Resolves explicit or dynamically discovered catalog slots using ``models.json``,
``model_capabilities.json``, and ``routers.json`` with zero hardcoded model IDs,
provider names, or static slot allowlists.
"""

from __future__ import annotations

import time
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.routing import resolve_router_entry, select_route

from .feedback_routing import load_routing_feedback, select_slots_with_feedback
from .namespace import live_model_check
from .routing_signals import (
    cooled_slot_ids,
    feedback_document,
    quota_document,
    task_domain_from_goal,
)


def _extract_catalog_entries(
    catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    collection_key: str,
) -> list[dict[str, Any]]:
    """Normalize a catalog root mapping or sequence into a list of entry dicts."""
    if catalog is None:
        return []
    raw = catalog.get(collection_key, []) if isinstance(catalog, Mapping) else list(catalog)
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, Mapping)]


def _candidate_ids_for_role(
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    *,
    workflow_role: str,
    delegation_tier: str | None,
    model_capabilities: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> list[str]:
    """Discover cataloged model IDs tagged for ``workflow_role`` and optional tier."""
    list_slots = live_model_check("list_model_slots_by_capability")
    slots = list_slots(
        models_catalog,
        workflow_role=workflow_role,
        delegation_tier=delegation_tier,
        model_capabilities=model_capabilities,
        onboarding_profiles=onboarding_profiles,
    )
    if not slots and delegation_tier is not None:
        slots = list_slots(
            models_catalog,
            workflow_role=workflow_role,
            model_capabilities=model_capabilities,
            onboarding_profiles=onboarding_profiles,
        )
    return [
        str(item["model_id"]).strip() for item in slots if str(item.get("model_id", "")).strip()
    ]


def _model_slot_id(model: Mapping[str, Any]) -> str:
    return str(model.get("model_id", "")).strip()


def _without_blocked(
    pool: Sequence[Mapping[str, Any]], blocked_ids: Collection[str]
) -> list[Mapping[str, Any]]:
    blocked = {str(item).strip() for item in blocked_ids if str(item).strip()}
    opened = [item for item in pool if _model_slot_id(item) not in blocked]
    return opened or list(pool)


def _filter_models_pool(
    models: Sequence[Mapping[str, Any]],
    candidate_ids: Sequence[str],
    *,
    exclude_id: str | None = None,
    blocked_ids: Collection[str] = (),
) -> list[Mapping[str, Any]]:
    """Select ordered candidate models while preferring distinct slots when requested."""
    if candidate_ids:
        allowed = {str(item).strip() for item in candidate_ids}
        base_pool = [model for model in models if _model_slot_id(model) in allowed]
    else:
        base_pool = list(models)
    pool = _without_blocked(base_pool, blocked_ids)
    if exclude_id is None:
        return pool
    distinct = [model for model in pool if _model_slot_id(model) != exclude_id]
    return distinct or pool


def _route_slot_from_pool(  # noqa: PLR0913
    models: Sequence[Mapping[str, Any]],
    candidate_ids: Sequence[str],
    *,
    router: Mapping[str, Any] | None,
    goal: Mapping[str, Any] | None,
    usage_snapshot: Mapping[str, Any] | None,
    allowed_model_statuses: Collection[str],
    exclude_id: str | None = None,
    blocked_ids: Collection[str] = (),
) -> tuple[str, dict[str, Any]]:
    """Route one eligible slot from ``models`` using catalog rules and readiness."""
    pool = _filter_models_pool(
        models, candidate_ids, exclude_id=exclude_id, blocked_ids=blocked_ids
    )
    if not pool:
        raise ValueError("models catalog contains zero eligible slots for dynamic resolution")

    if router is not None:
        decision = select_route(
            models=pool,
            router=router,
            goal=goal,
            usage_snapshot=usage_snapshot,
            allowed_model_statuses=allowed_model_statuses,
            run_shadow=False,
        )
        selected = decision.get("selected_model_id")
        if isinstance(selected, str) and selected.strip():
            return selected.strip(), {
                "model_id": selected.strip(),
                "selection_mode": "catalog_routed",
                "router_id": str(decision.get("router_id", "")),
                "matched_rule_id": decision.get("matched_rule_id"),
                "delegation_tier": decision.get("selected_delegation_tier"),
                "fallback_chain_candidates": list(decision.get("fallback_chain_candidates", [])),
            }

    fallback_entry = pool[0]
    fallback_id = str(fallback_entry["model_id"]).strip()
    return fallback_id, {
        "model_id": fallback_id,
        "selection_mode": "capability_fallback",
        "router_id": str(router["router_id"]) if isinstance(router, Mapping) else None,
        "matched_rule_id": None,
        "delegation_tier": fallback_entry.get("delegation_tier"),
        "fallback_chain_candidates": [
            str(item["model_id"]).strip() for item in pool if str(item.get("model_id", "")).strip()
        ],
    }


def _resolve_active_router(
    routers_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    router_id: str | None,
) -> Mapping[str, Any] | None:
    """Resolve the active catalog router entry when a routers catalog is supplied."""
    routers = _extract_catalog_entries(routers_catalog, "routers")
    if not routers:
        return None
    entry, _err = resolve_router_entry(routers, router_id)
    return entry


def _build_explicit_summary(
    slot_id: str,
    models: Sequence[Mapping[str, Any]],
    router_id: str | None,
) -> dict[str, Any]:
    """Build routing provenance metadata for an explicitly requested slot ID."""
    matched = next(
        (m for m in models if str(m.get("model_id", "")).strip() == slot_id),
        None,
    )
    return {
        "model_id": slot_id,
        "selection_mode": "explicit",
        "router_id": router_id,
        "matched_rule_id": None,
        "delegation_tier": matched.get("delegation_tier") if isinstance(matched, Mapping) else None,
        "fallback_chain_candidates": [slot_id],
    }


def _clean_optional_str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _resolve_single_role(  # noqa: PLR0913
    *,
    explicit_slot_id: str | None,
    workflow_role: str,
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    models: Sequence[Mapping[str, Any]],
    router: Mapping[str, Any] | None,
    active_router_id: str | None,
    goal_map: Mapping[str, Any],
    model_capabilities: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    usage_snapshot: Mapping[str, Any] | None,
    allowed_model_statuses: Collection[str],
    exclude_id: str | None = None,
    blocked_ids: Collection[str] = (),
) -> tuple[str, dict[str, Any]]:
    """Resolve one explicit or catalog-routed slot for ``workflow_role``."""
    clean_explicit = _clean_optional_str(explicit_slot_id)
    if clean_explicit is not None:
        return clean_explicit, _build_explicit_summary(clean_explicit, models, active_router_id)
    tier = _clean_optional_str(goal_map.get("delegation_tier"))
    candidate_ids = _candidate_ids_for_role(
        models_catalog,
        workflow_role=workflow_role,
        delegation_tier=tier,
        model_capabilities=model_capabilities,
        onboarding_profiles=onboarding_profiles,
    )
    return _route_slot_from_pool(
        models,
        candidate_ids,
        router=router,
        goal=goal_map or None,
        usage_snapshot=usage_snapshot,
        allowed_model_statuses=allowed_model_statuses,
        exclude_id=exclude_id,
        blocked_ids=() if clean_explicit is not None else blocked_ids,
    )


def resolve_drafter_and_checker_slots(  # noqa: PLR0913
    *,
    drafter_slot_id: str | None,
    checker_slot_id: str | None,
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    routers_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    router_id: str | None = None,
    model_capabilities: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    goal: Mapping[str, Any] | None = None,
    checker_goal: Mapping[str, Any] | None = None,
    usage_snapshot: Mapping[str, Any] | None = None,
    allowed_model_statuses: Collection[str] = ("active", "planned"),
    prefer_distinct_checker: bool = True,
    blocked_slot_ids: Collection[str] = (),
) -> tuple[str, str, dict[str, Any]]:
    """Resolve drafter and mismatch-checker slot IDs dynamically from catalog metadata."""
    models = _extract_catalog_entries(models_catalog, "models")
    if not models:
        raise ValueError("models catalog contains zero model slots")
    router = _resolve_active_router(routers_catalog, router_id)
    active_router_id = str(router["router_id"]) if isinstance(router, Mapping) else router_id
    goal_map = dict(goal) if isinstance(goal, Mapping) else {}
    eff_checker_goal = (
        dict(checker_goal)
        if isinstance(checker_goal, Mapping)
        else {k: v for k, v in goal_map.items() if k != "delegation_tier"}
    )

    resolved_drafter, drafter_meta = _resolve_single_role(
        explicit_slot_id=drafter_slot_id,
        workflow_role="drafter",
        models_catalog=models_catalog,
        models=models,
        router=router,
        active_router_id=active_router_id,
        goal_map=goal_map,
        model_capabilities=model_capabilities,
        onboarding_profiles=onboarding_profiles,
        usage_snapshot=usage_snapshot,
        allowed_model_statuses=allowed_model_statuses,
        blocked_ids=blocked_slot_ids,
    )
    resolved_checker, checker_meta = _resolve_single_role(
        explicit_slot_id=checker_slot_id,
        workflow_role="mismatch_checker",
        models_catalog=models_catalog,
        models=models,
        router=router,
        active_router_id=active_router_id,
        goal_map=eff_checker_goal,
        model_capabilities=model_capabilities,
        onboarding_profiles=onboarding_profiles,
        usage_snapshot=usage_snapshot,
        allowed_model_statuses=allowed_model_statuses,
        exclude_id=resolved_drafter if prefer_distinct_checker else None,
        blocked_ids=blocked_slot_ids,
    )
    return (
        resolved_drafter,
        resolved_checker,
        {
            "router_id": active_router_id,
            "drafter": drafter_meta,
            "checker": checker_meta,
        },
    )


def resolve_slots_with_optional_feedback(  # noqa: PLR0913
    *,
    drafter_slot_id: str | None,
    checker_slot_id: str | None,
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    routers_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    usage_snapshot: Mapping[str, Any] | None,
    feedback: Mapping[str, Any] | None,
    prefer_distinct_checker: bool,
    resolver_kwargs: Mapping[str, Any],
    quota_state: Mapping[str, Any] | None = None,
    quota_state_path: Path | None = None,
    routing_feedback_path: Path | str | None = None,
    task_domain: str | None = None,
    loaded_local_models: Collection[str] | None = None,
    now: float | None = None,
) -> tuple[str, str, dict[str, Any]]:
    """Use fresh feedback and open quota slots, else delegate to catalog slot routing."""
    moment = time.time() if now is None else float(now)
    state = quota_document(quota_state, quota_state_path)
    cooled = cooled_slot_ids(state, _extract_catalog_entries(models_catalog, "models"), moment)
    goal = resolver_kwargs.get("goal")
    domain = task_domain or task_domain_from_goal(goal if isinstance(goal, Mapping) else None)
    live_feedback = feedback_document(feedback, routing_feedback_path, load_routing_feedback)
    if fb_pick := select_slots_with_feedback(
        models_catalog=models_catalog,
        usage_snapshot=usage_snapshot,
        feedback=live_feedback,
        drafter_slot_id=drafter_slot_id,
        checker_slot_id=checker_slot_id,
        allowed_model_statuses=resolver_kwargs["allowed_model_statuses"],
        prefer_distinct_checker=prefer_distinct_checker,
        quota_state=state,
        task_domain=domain,
        loaded_local_models=loaded_local_models,
        now=moment,
    ):
        drafter, checker, meta = fb_pick
        meta["quota_cooldowns_applied"] = bool(cooled)
        return drafter, checker, meta
    drafter, checker, summary = resolve_drafter_and_checker_slots(
        drafter_slot_id=drafter_slot_id,
        checker_slot_id=checker_slot_id,
        models_catalog=models_catalog,
        routers_catalog=routers_catalog,
        usage_snapshot=usage_snapshot,
        prefer_distinct_checker=prefer_distinct_checker,
        blocked_slot_ids=cooled,
        **resolver_kwargs,
    )
    summary["routing_feedback_applied"] = False
    summary["quota_cooldowns_applied"] = bool(cooled)
    return drafter, checker, summary
