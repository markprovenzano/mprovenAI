"""Catalog route selection, shadow evaluation, and the public catalog entrypoint."""

from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.routing_engine.constants import (
    DEFAULT_ESTIMATED_INPUT_TOKENS,
    MODELS_CATALOG_PATH,
    ROUTERS_CATALOG_PATH,
    load_models_catalog,
    load_routers_catalog,
    resolve_context_tier,
    resolve_router_entry,
)
from mprovenAI.harness.routing_engine.delegation import (
    _expand_fallback_targets,
    _extract_requested_delegation_tier,
    _match_selection_rules,
)
from mprovenAI.harness.routing_engine.outcomes import (
    _extract_required_capabilities,
    _resolve_input_tokens,
    _resolve_selected_delegation_tier,
    _resolve_selection_outcome,
    _summarize_unavailability,
)
from mprovenAI.harness.routing_engine.scoring import (
    _collect_eligible_candidates,
    _compute_propensities,
    _extract_weights,
    _rank_candidates,
)
from mprovenAI.harness.routing_engine.usage import _compute_usage_headroom_ratio


def evaluate_shadow_routing(  # noqa: PLR0913
    *,
    primary_router: Mapping[str, Any],
    primary_selected_model_id: str | None,
    primary_selected_score: float,
    models: Sequence[Mapping[str, Any]],
    goal: Mapping[str, Any] | None = None,
    usage_snapshot: Mapping[str, Any] | None = None,
    harness_profile: Mapping[str, Any] | None = None,
    shadow_router: Mapping[str, Any] | None = None,
    required_capabilities: Collection[str] = (),
    estimated_input_tokens: int = DEFAULT_ESTIMATED_INPUT_TOKENS,
    allowed_model_statuses: Collection[str] = ("active", "planned"),
) -> dict[str, Any]:
    """Run counterfactual shadow evaluation without mutating active routing execution."""
    active_shadow_router = (
        dict(shadow_router) if shadow_router is not None else dict(primary_router)
    )
    rl_policy = active_shadow_router.get("rl_policy")
    policy_map: Mapping[str, Any] = rl_policy if isinstance(rl_policy, Mapping) else {}
    min_propensity = float(policy_map.get("min_propensity", 0.05))
    policy_version = str(policy_map.get("policy_version", "0.1.0"))

    if shadow_router is None:
        base_weights = _extract_weights(primary_router)
        active_shadow_router["router_type"] = "contextual_bandit"
        active_shadow_router["scoring_weights"] = {
            **base_weights,
            "rl_prior": min(1.0, base_weights.get("rl_prior", 0.15) + 0.35),
        }

    decision = select_route(
        models=models,
        router=active_shadow_router,
        goal=goal,
        usage_snapshot=usage_snapshot,
        harness_profile=harness_profile,
        required_capabilities=required_capabilities,
        estimated_input_tokens=estimated_input_tokens,
        allowed_model_statuses=allowed_model_statuses,
        run_shadow=False,
    )
    ranked = decision["ranked_candidates"]
    propensities = _compute_propensities(ranked, min_propensity)
    shadow_model_id = decision["selected_model_id"]
    shadow_score = float(decision["selected_score"])
    propensity_target = primary_selected_model_id or shadow_model_id
    propensity = propensities.get(str(propensity_target), 1.0 if not ranked else min_propensity)
    shadow_router_id = (
        str(shadow_router["router_id"])
        if shadow_router is not None
        else f"{primary_router['router_id']}:shadow_rl_prior"
    )
    return {
        "shadow_router_id": shadow_router_id,
        "shadow_model_id": shadow_model_id,
        "selected_score": round(max(0.0, min(1.0, primary_selected_score)), 6),
        "shadow_score": round(max(0.0, min(1.0, shadow_score)), 6),
        "propensity_score": round(max(0.0, min(1.0, propensity)), 6),
        "agreed": shadow_model_id == primary_selected_model_id,
        "candidates_considered": [str(item["model_id"]) for item in ranked],
        "degraded_for_quota": bool(decision["degraded_for_quota"]),
        "context_tier": str(decision["context_tier"]),
        "policy_version": policy_version,
    }


def select_route(  # noqa: PLR0913
    *,
    models: Sequence[Mapping[str, Any]],
    router: Mapping[str, Any],
    goal: Mapping[str, Any] | None = None,
    usage_snapshot: Mapping[str, Any] | None = None,
    harness_profile: Mapping[str, Any] | None = None,
    required_capabilities: Collection[str] = (),
    estimated_input_tokens: int | None = None,
    allowed_model_statuses: Collection[str] = ("active",),
    shadow_router: Mapping[str, Any] | None = None,
    run_shadow: bool = True,
    shadow_allowed_statuses: Collection[str] | None = None,
) -> dict[str, Any]:
    """Deterministically select a model slot or fallback target strictly from catalog rules."""
    goal_map: Mapping[str, Any] = goal if isinstance(goal, Mapping) else {}
    complexity = str(goal_map.get("complexity", "standard")).strip().lower()
    task_priority = str(goal_map.get("task_priority", "normal")).strip().lower()
    requested_delegation_tier = _extract_requested_delegation_tier(goal)
    tokens = _resolve_input_tokens(estimated_input_tokens, goal)
    context_tier = resolve_context_tier(router, goal, estimated_input_tokens=tokens)
    caps = _extract_required_capabilities(goal, required_capabilities)

    eligible, rejected = _collect_eligible_candidates(
        models,
        router=router,
        goal=goal,
        usage_snapshot=usage_snapshot,
        harness_profile=harness_profile,
        required_capabilities=caps,
        required_context_tier=context_tier,
        estimated_input_tokens=tokens,
        allowed_model_statuses=allowed_model_statuses,
    )
    models_by_id = {str(entry["model_id"]).strip(): entry for entry in models}
    matched_rule_id, matched_slots = _match_selection_rules(
        router,
        complexity=complexity,
        task_priority=task_priority,
        context_tier=context_tier,
        models_by_id=models_by_id,
        models=models,
        delegation_tier=requested_delegation_tier,
    )
    ranked, degraded = _rank_candidates(
        eligible,
        router=router,
        matched_slots=matched_slots,
        task_priority=task_priority,
        overall_headroom=_compute_usage_headroom_ratio(usage_snapshot),
        has_usage_snapshot=usage_snapshot is not None,
    )
    (
        selected_model_id,
        selected_target,
        selected_score,
        estimated_cost,
        confidence,
        escalate_tie,
    ) = _resolve_selection_outcome(ranked, router)
    selected_delegation_tier = _resolve_selected_delegation_tier(selected_model_id, models_by_id)
    fallback_candidates = _expand_fallback_targets(
        [str(item["model_id"]) for item in ranked],
        models_by_id,
    )
    availability_status, user_guidance = _summarize_unavailability(selected_model_id, rejected)

    rl_policy = router.get("rl_policy")
    policy_map: Mapping[str, Any] = rl_policy if isinstance(rl_policy, Mapping) else {}
    propensities = _compute_propensities(ranked, float(policy_map.get("min_propensity", 0.05)))
    propensity_score = (
        propensities.get(selected_model_id, 1.0) if selected_model_id is not None else 1.0
    )

    shadow_eval: dict[str, Any] | None = None
    shadow_enabled = shadow_router is not None or (
        policy_map.get("shadow_mode") is True and policy_map.get("log_counterfactuals") is True
    )
    if run_shadow and shadow_enabled:
        shadow_eval = evaluate_shadow_routing(
            primary_router=router,
            primary_selected_model_id=selected_model_id,
            primary_selected_score=selected_score,
            models=models,
            goal=goal,
            usage_snapshot=usage_snapshot,
            harness_profile=harness_profile,
            shadow_router=shadow_router,
            required_capabilities=caps,
            estimated_input_tokens=tokens,
            allowed_model_statuses=(
                allowed_model_statuses
                if shadow_allowed_statuses is None
                else shadow_allowed_statuses
            ),
        )

    return {
        "router_id": str(router["router_id"]),
        "router_type": str(router.get("router_type", "deterministic_rule")),
        "selected_target": selected_target,
        "selected_model_id": selected_model_id,
        "selected_delegation_tier": selected_delegation_tier,
        "requested_delegation_tier": requested_delegation_tier,
        "selected_score": round(selected_score, 6),
        "confidence": round(confidence, 6),
        "propensity_score": round(propensity_score, 6),
        "estimated_cost_usd": round(estimated_cost, 8),
        "context_tier": context_tier,
        "matched_rule_id": matched_rule_id,
        "degraded_for_quota": degraded,
        "escalate_tie": escalate_tie,
        "availability_status": availability_status,
        "user_guidance": user_guidance,
        "fallback_chain_candidates": fallback_candidates,
        "ranked_candidates": [
            {
                "model_id": item["model_id"],
                "delegation_tier": item["model"].get("delegation_tier"),
                "score": item["score"],
                "estimated_cost_usd": item["estimated_cost_usd"],
                "quota_headroom": item["quota_headroom"],
                "health_status": item["health_status"],
                "components": dict(item["components"]),
            }
            for item in ranked
        ],
        "rejected_candidates": rejected,
        "shadow_evaluation": shadow_eval,
    }


def route_from_catalogs(  # noqa: PLR0913
    *,
    models_catalog_path: Path = MODELS_CATALOG_PATH,
    routers_catalog_path: Path = ROUTERS_CATALOG_PATH,
    router_id: str | None = None,
    shadow_router_id: str | None = None,
    goal: Mapping[str, Any] | None = None,
    usage_snapshot: Mapping[str, Any] | None = None,
    harness_profile: Mapping[str, Any] | None = None,
    required_capabilities: Collection[str] = (),
    estimated_input_tokens: int | None = None,
    allowed_model_statuses: Collection[str] = ("active",),
    shadow_allowed_statuses: Collection[str] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Load models and routers catalogs defensively and evaluate a routing decision."""
    models, model_errors = load_models_catalog(models_catalog_path)
    routers, router_errors = load_routers_catalog(routers_catalog_path)
    if model_errors or router_errors:
        return None, "; ".join(model_errors + router_errors)

    effective_router_id = router_id
    if effective_router_id is None and isinstance(goal, Mapping):
        raw_goal_router = goal.get("router_id")
        if isinstance(raw_goal_router, str) and raw_goal_router.strip():
            effective_router_id = raw_goal_router.strip()
    if effective_router_id is None and isinstance(harness_profile, Mapping):
        raw_default = harness_profile.get("default_router_id")
        if isinstance(raw_default, str) and raw_default.strip():
            effective_router_id = raw_default.strip()

    router, router_err = resolve_router_entry(routers, effective_router_id)
    if router_err is not None or router is None:
        return None, router_err

    shadow_router: dict[str, Any] | None = None
    if shadow_router_id is not None:
        shadow_router, shadow_err = resolve_router_entry(routers, shadow_router_id)
        if shadow_err is not None:
            return None, shadow_err

    decision = select_route(
        models=models,
        router=router,
        goal=goal,
        usage_snapshot=usage_snapshot,
        harness_profile=harness_profile,
        required_capabilities=required_capabilities,
        estimated_input_tokens=estimated_input_tokens,
        allowed_model_statuses=allowed_model_statuses,
        shadow_router=shadow_router,
        shadow_allowed_statuses=shadow_allowed_statuses,
    )
    return decision, None
