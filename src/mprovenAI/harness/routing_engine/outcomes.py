"""Selection outcome resolution, token estimates, and availability guidance."""

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from mprovenAI.harness.routing_engine.constants import (
    DEFAULT_ESTIMATED_INPUT_TOKENS,
    TIE_EPSILON,
    _is_non_negative_int,
)


def _extract_required_capabilities(
    goal: Mapping[str, Any] | None,
    extra: Collection[str],
) -> tuple[str, ...]:
    """Merge capability requirements from ``goal`` and caller-supplied constraints."""
    caps: list[str] = [
        str(item).strip() for item in extra if isinstance(item, str) and item.strip()
    ]
    if isinstance(goal, Mapping):
        raw = goal.get("required_capabilities")
        if isinstance(raw, list):
            caps.extend(str(item).strip() for item in raw if isinstance(item, str) and item.strip())
    return tuple(dict.fromkeys(caps))


def _resolve_selection_outcome(
    ranked: Sequence[dict[str, Any]],
    router: Mapping[str, Any],
) -> tuple[str | None, str, float, float, float, bool]:
    """Resolve (model_id, target, score, cost, confidence, escalate_tie) from ranked candidates."""
    fallback_target = str(router.get("default_fallback_target", "init_handler"))
    if not ranked:
        return None, fallback_target, 0.0, 0.0, 0.0, False

    top = ranked[0]
    selected_score = float(top["score"])
    confidence = 1.0 if router.get("router_type") == "deterministic_rule" else selected_score
    tie_rule = str(router.get("tie_breaker_rule", "first_catalog_order")).strip()
    is_tie = (
        tie_rule == "escalate_human"
        and len(ranked) > 1
        and abs(float(ranked[0]["score"]) - float(ranked[1]["score"])) <= TIE_EPSILON
    )
    if is_tie:
        return None, fallback_target, selected_score, 0.0, confidence, True
    if confidence >= float(router.get("confidence_threshold", 0.0)):
        model_id = str(top["model_id"])
        return (
            model_id,
            model_id,
            selected_score,
            float(top["estimated_cost_usd"]),
            confidence,
            False,
        )
    return None, fallback_target, selected_score, 0.0, confidence, False


def _resolve_input_tokens(
    estimated_input_tokens: int | None,
    goal: Mapping[str, Any] | None,
) -> int:
    """Resolve positive input token estimate from explicit argument, goal, or default."""
    if estimated_input_tokens is not None:
        return max(0, int(estimated_input_tokens))
    if isinstance(goal, Mapping) and _is_non_negative_int(goal.get("estimated_input_tokens")):
        return int(goal["estimated_input_tokens"])
    return DEFAULT_ESTIMATED_INPUT_TOKENS


def _summarize_unavailability(
    selected_model_id: str | None,
    rejected: Mapping[str, str],
) -> tuple[str, str | None]:
    """Classify slot availability and provide plain-English guidance when none are eligible."""
    if selected_model_id is not None:
        return "available", None
    reasons = [str(reason).lower() for reason in rejected.values()]
    quota_markers = ("rate_limited", "remaining_rpm", "remaining_tpm", "remaining_daily", "budget")
    if reasons and any(any(marker in text for marker in quota_markers) for text in reasons):
        return (
            "quota_exhausted",
            "All eligible model slots have exhausted their rate limit, quota, or budget "
            "headroom. Wait for cooldown reset, switch to a zero-cost local slot in "
            "catalogs/models.json, or update budget limits in user configuration.",
        )
    offline_markers = ("unavailable", "cooldown")
    if reasons and any(any(marker in text for marker in offline_markers) for text in reasons):
        return (
            "offline_or_unhealthy",
            "Every matching model slot is currently offline, unhealthy, or in cooldown. "
            "Start an available local inference runtime or enable an alternate fallback slot "
            "in catalogs/models.json.",
        )
    return (
        "no_eligible_slots",
        "Zero active model slots matched the current goal constraints. "
        "Continue with deterministic handlers, or activate a matching slot in "
        "catalogs/models.json.",
    )


def _resolve_selected_delegation_tier(
    selected_model_id: str | None,
    models_by_id: Mapping[str, Mapping[str, Any]],
) -> str | None:
    """Resolve ``delegation_tier`` string for ``selected_model_id`` when present."""
    if selected_model_id is None or selected_model_id not in models_by_id:
        return None
    raw_tier = models_by_id[selected_model_id].get("delegation_tier")
    return raw_tier.strip() if isinstance(raw_tier, str) and raw_tier.strip() else None
