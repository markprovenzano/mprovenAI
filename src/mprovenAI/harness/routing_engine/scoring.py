"""Candidate scoring, quota degradation, propensity scores, and ranking."""

import math
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from mprovenAI.harness.routing_engine.constants import (
    DEFAULT_SCORING_WEIGHTS,
    _is_number,
    estimate_invocation_cost_usd,
)
from mprovenAI.harness.routing_engine.constraints import (
    _check_budget_and_latency,
    _check_capabilities_and_context,
    _check_privacy_and_harness,
    _check_usage_health,
    _effective_min_bound,
    _slot_quota_headroom,
)
from mprovenAI.harness.routing_engine.delegation import (
    _check_delegation_tier_policy,
    _extract_requested_delegation_tier,
)
from mprovenAI.harness.routing_engine.usage import (
    _compute_usage_headroom_ratio,
    _index_usage_models,
)


def _score_candidate(  # noqa: PLR0913
    model: Mapping[str, Any],
    *,
    weights: Mapping[str, float],
    estimated_cost_usd: float,
    max_latency_ms: float,
    quota_headroom: float,
    health_status: str,
) -> tuple[float, dict[str, float]]:
    """Compute normalized weighted score and component breakdown for one eligible slot."""
    priors = model.get("eval_priors")
    if isinstance(priors, Mapping):
        schema_rate = float(priors.get("schema_adherence_rate", 0.5))
        gate_rate = float(priors.get("gate_pass_rate", 0.5))
        quality = max(0.0, min(1.0, (schema_rate + gate_rate) / 2.0))
    else:
        quality = 0.5
    if health_status == "degraded":
        quality *= 0.7

    cost_score = 1.0 if estimated_cost_usd <= 0 else 1.0 / (1.0 + estimated_cost_usd * 10.0)
    latency_ms = float(model.get("latency_p95_ms", 0))
    latency_scale = max(1.0, max_latency_ms)
    latency_score = max(0.0, min(1.0, 1.0 - (latency_ms / (latency_scale * 1.25))))
    rl_prior = max(0.0, min(1.0, float(model.get("rl_prior_weight", 0.5))))

    components = {
        "quality": round(quality, 6),
        "cost": round(cost_score, 6),
        "latency": round(latency_score, 6),
        "quota_headroom": round(quota_headroom, 6),
        "rl_prior": round(rl_prior, 6),
    }
    total_weight = sum(max(0.0, float(weights.get(key, 0.0))) for key in components)
    if total_weight <= 0:
        return round(quality, 6), components
    weighted_sum = sum(
        max(0.0, float(weights.get(key, 0.0))) * components[key] for key in components
    )
    return round(weighted_sum / total_weight, 6), components


def _extract_weights(router: Mapping[str, Any]) -> dict[str, float]:
    """Extract normalized scoring_weights from a router entry."""
    raw = router.get("scoring_weights")
    weights = dict(DEFAULT_SCORING_WEIGHTS)
    if isinstance(raw, Mapping):
        for key in weights:
            val = raw.get(key)
            if _is_number(val) and float(val) >= 0:
                weights[key] = float(val)
    return weights


def _apply_quota_degradation(
    candidates: Sequence[dict[str, Any]],
    router: Mapping[str, Any],
    *,
    task_priority: str,
    overall_headroom: float,
    has_usage_snapshot: bool,
) -> tuple[list[dict[str, Any]], bool]:
    """Downgrade low/normal priority traffic to economical fallback tiers under low headroom."""
    policy = router.get("quota_degradation_policy")
    if not has_usage_snapshot or not isinstance(policy, Mapping):
        return list(candidates), False

    threshold = float(policy.get("low_headroom_ratio", 0.0))
    downgrade_priorities = policy.get("downgrade_priorities", [])
    fallback_tier = str(policy.get("fallback_tier", "local")).strip()
    if overall_headroom > threshold or task_priority not in downgrade_priorities:
        return list(candidates), False

    economical = [
        item
        for item in candidates
        if str(item["model"].get("tier", "")).strip() == fallback_tier
        or str(item["model"].get("privacy_tier", "")).strip() == "local_only"
    ]
    if economical:
        return economical, True
    return list(candidates), True


def _sort_key_for_candidate(
    candidate: Mapping[str, Any],
    tie_breaker: str,
) -> tuple[Any, ...]:
    """Build deterministic sort key applying score plus catalog ``tie_breaker_rule``."""
    score = -round(float(candidate["score"]), 6)
    rule_rank = int(candidate["rule_rank"])
    catalog_idx = int(candidate["catalog_index"])
    cost = float(candidate["estimated_cost_usd"])
    latency = float(candidate["model"].get("latency_p95_ms", 0))
    quality = -float(candidate["components"]["quality"])
    if tie_breaker == "lowest_cost":
        return (score, cost, latency, rule_rank, catalog_idx)
    if tie_breaker == "highest_reliability":
        return (score, quality, rule_rank, catalog_idx)
    return (score, rule_rank, catalog_idx)


def _compute_propensities(
    ranked: Sequence[Mapping[str, Any]],
    min_propensity: float,
) -> dict[str, float]:
    """Compute deterministic softmax propensities bounded below by ``min_propensity``."""
    if not ranked:
        return {}
    if len(ranked) == 1:
        return {str(ranked[0]["model_id"]): 1.0}
    scores = [float(item["score"]) * 4.0 for item in ranked]
    peak = max(scores)
    exps = [math.exp(val - peak) for val in scores]
    total = sum(exps) or 1.0
    raw_probs = [val / total for val in exps]
    floor = max(0.0, min(float(min_propensity), 1.0 / len(ranked)))
    adjusted = [max(floor, prob) for prob in raw_probs]
    norm = sum(adjusted) or 1.0
    return {
        str(item["model_id"]): round(prob / norm, 6)
        for item, prob in zip(ranked, adjusted, strict=True)
    }


def _collect_eligible_candidates(  # noqa: PLR0913
    models: Sequence[Mapping[str, Any]],
    *,
    router: Mapping[str, Any],
    goal: Mapping[str, Any] | None,
    usage_snapshot: Mapping[str, Any] | None,
    harness_profile: Mapping[str, Any] | None,
    required_capabilities: Collection[str],
    required_context_tier: str,
    estimated_input_tokens: int,
    allowed_model_statuses: Collection[str],
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Filter cataloged models against hard constraints and score each eligible candidate."""
    usage_by_id = _index_usage_models(usage_snapshot)
    overall_headroom = _compute_usage_headroom_ratio(usage_snapshot)
    remaining_budget = (
        float(usage_snapshot["remaining_budget_usd"])
        if isinstance(usage_snapshot, Mapping)
        and _is_number(usage_snapshot.get("remaining_budget_usd"))
        else None
    )
    max_cost = _effective_min_bound(
        [
            goal.get("max_cost_usd") if isinstance(goal, Mapping) else None,
            harness_profile.get("max_cost_usd_per_run")
            if isinstance(harness_profile, Mapping)
            else None,
            router.get("budget_cap_usd"),
        ]
    )
    max_latency = _effective_min_bound(
        [
            goal.get("max_latency_ms") if isinstance(goal, Mapping) else None,
            router.get("max_latency_ms"),
        ]
    )
    weights = _extract_weights(router)
    enforce_tier = bool(router.get("context_tier_routing", True))
    requested_delegation_tier = _extract_requested_delegation_tier(goal)

    eligible: list[dict[str, Any]] = []
    rejected: dict[str, str] = {}
    for index, model in enumerate(models):
        model_id = str(model["model_id"]).strip()
        status = str(model.get("status", "planned")).strip()
        if status not in allowed_model_statuses:
            rejected[model_id] = f"status {status} outside allowed {sorted(allowed_model_statuses)}"
            continue

        est_cost = estimate_invocation_cost_usd(
            model,
            estimated_input_tokens=estimated_input_tokens,
        )
        model_usage = usage_by_id.get(model_id)
        reason = (
            _check_privacy_and_harness(model, goal, harness_profile)
            or _check_delegation_tier_policy(model, requested_delegation_tier, router)
            or _check_capabilities_and_context(
                model,
                required_capabilities=required_capabilities,
                required_context_tier=required_context_tier,
                enforce_context_tier=enforce_tier,
                estimated_input_tokens=estimated_input_tokens,
            )
            or _check_usage_health(
                model_usage,
                usage_snapshot,
                estimated_input_tokens=estimated_input_tokens,
            )
            or _check_budget_and_latency(
                model,
                estimated_cost_usd=est_cost,
                max_cost_usd=max_cost,
                max_latency_ms=max_latency,
                remaining_budget_usd=remaining_budget,
            )
        )
        if reason is not None:
            rejected[model_id] = reason
            continue

        health_status = (
            str(model_usage.get("health_status", "healthy")) if model_usage else "healthy"
        )
        slot_headroom = _slot_quota_headroom(model, model_usage, overall_headroom)
        score, components = _score_candidate(
            model,
            weights=weights,
            estimated_cost_usd=est_cost,
            max_latency_ms=max_latency or float(router.get("max_latency_ms", 10000)),
            quota_headroom=slot_headroom,
            health_status=health_status,
        )
        eligible.append(
            {
                "model_id": model_id,
                "model": dict(model),
                "catalog_index": index,
                "rule_rank": index,
                "estimated_cost_usd": est_cost,
                "quota_headroom": round(slot_headroom, 6),
                "health_status": health_status,
                "score": score,
                "components": components,
            }
        )
    return eligible, rejected


def _rank_candidates(  # noqa: PLR0913
    eligible: Sequence[dict[str, Any]],
    *,
    router: Mapping[str, Any],
    matched_slots: Sequence[str],
    task_priority: str,
    overall_headroom: float,
    has_usage_snapshot: bool,
) -> tuple[list[dict[str, Any]], bool]:
    """Apply quota degradation, selection-rule slot ordering, and tie-breaking."""
    pool, degraded = _apply_quota_degradation(
        eligible,
        router,
        task_priority=task_priority,
        overall_headroom=overall_headroom,
        has_usage_snapshot=has_usage_snapshot,
    )
    if matched_slots:
        rank_map = {slot_id: pos for pos, slot_id in enumerate(matched_slots)}
        rule_pool = [
            {**item, "rule_rank": rank_map[item["model_id"]]}
            for item in pool
            if item["model_id"] in rank_map
        ]
        if rule_pool:
            pool = rule_pool

    tie_breaker = str(router.get("tie_breaker_rule", "first_catalog_order")).strip()
    if matched_slots and router.get("router_type") == "deterministic_rule":
        ranked = sorted(
            pool,
            key=lambda item: (int(item["rule_rank"]), -float(item["score"]), item["catalog_index"]),
        )
    else:
        ranked = sorted(pool, key=lambda item: _sort_key_for_candidate(item, tie_breaker))
    return ranked, degraded
