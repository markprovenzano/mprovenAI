"""Hard eligibility checks for privacy, capability, context, health, and budget."""

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from mprovenAI.harness.routing_engine.constants import (
    CONTEXT_TIER_RANK,
    PRIVACY_TIER_STRICTNESS,
    _is_non_negative_int,
    _is_number,
)


def _effective_min_bound(values: Sequence[Any]) -> float | None:
    """Return the minimum numeric bound across non-None inputs."""
    numeric = [float(val) for val in values if _is_number(val)]
    return min(numeric) if numeric else None


def _check_privacy_and_harness(
    model: Mapping[str, Any],
    goal: Mapping[str, Any] | None,
    harness_profile: Mapping[str, Any] | None,
) -> str | None:
    """Return rejection reason when privacy_tier or harness_type constraints fail."""
    model_privacy = str(model.get("privacy_tier", "cloud_standard")).strip()
    model_rank = PRIVACY_TIER_STRICTNESS.get(model_privacy, 0)
    if isinstance(goal, Mapping):
        req_privacy = goal.get("data_privacy_tier")
        if (
            isinstance(req_privacy, str)
            and req_privacy.strip() in PRIVACY_TIER_STRICTNESS
            and model_rank < PRIVACY_TIER_STRICTNESS[req_privacy.strip()]
        ):
            return f"privacy_tier {model_privacy} weaker than required {req_privacy.strip()}"

    if isinstance(harness_profile, Mapping):
        allowed_privacy = harness_profile.get("allowed_privacy_tiers")
        if (
            isinstance(allowed_privacy, list)
            and allowed_privacy
            and model_privacy not in allowed_privacy
        ):
            return f"privacy_tier {model_privacy} excluded by harness profile"
        harness_type = harness_profile.get("harness_type")
        allowed_types = model.get("allowed_harness_types")
        if (
            isinstance(harness_type, str)
            and harness_type.strip()
            and isinstance(allowed_types, list)
            and allowed_types
            and harness_type.strip() not in allowed_types
        ):
            return f"harness_type {harness_type.strip()} excluded by model slot"
    return None


def _check_capabilities_and_context(  # noqa: PLR0913
    model: Mapping[str, Any],
    *,
    required_capabilities: Collection[str],
    required_context_tier: str,
    enforce_context_tier: bool,
    estimated_input_tokens: int,
) -> str | None:
    """Return rejection reason when capability tags or context capacity fail."""
    raw_caps = model.get("capabilities", [])
    model_caps = {str(item).strip() for item in raw_caps if isinstance(item, str)}
    missing = sorted(cap for cap in required_capabilities if cap not in model_caps)
    if missing:
        return f"missing capabilities: {missing}"

    if enforce_context_tier:
        model_tier = str(model.get("context_tier", "small")).strip()
        if CONTEXT_TIER_RANK.get(model_tier, 0) < CONTEXT_TIER_RANK.get(required_context_tier, 0):
            return f"context_tier {model_tier} below required {required_context_tier}"

    max_input = int(model.get("max_input_tokens") or model.get("context_window") or 0)
    if estimated_input_tokens > 0 and max_input < estimated_input_tokens:
        return f"max_input_tokens {max_input} below required {estimated_input_tokens}"
    return None


def _check_usage_health(
    model_usage: Mapping[str, Any] | None,
    usage_snapshot: Mapping[str, Any] | None,
    *,
    estimated_input_tokens: int,
) -> str | None:
    """Return rejection reason when per-slot health, cooldown, or rate quota blocks selection."""
    if model_usage is None:
        return None
    health = str(model_usage.get("health_status", "healthy")).strip()
    if health in {"unavailable", "rate_limited"}:
        return f"slot health_status is {health}"

    cooldown = model_usage.get("cooldown_until_utc")
    snap_at = usage_snapshot.get("snapshot_at_utc") if isinstance(usage_snapshot, Mapping) else None
    if isinstance(cooldown, str) and isinstance(snap_at, str) and cooldown > snap_at:
        return f"slot in cooldown until {cooldown}"

    rem_rpm = model_usage.get("remaining_rpm")
    if _is_non_negative_int(rem_rpm) and int(rem_rpm) == 0:
        return "remaining_rpm exhausted"

    required_tokens = max(1, estimated_input_tokens)
    for field_name in ("remaining_tpm", "remaining_daily_tokens"):
        remaining = model_usage.get(field_name)
        if _is_non_negative_int(remaining) and int(remaining) < required_tokens:
            return f"{field_name} ({remaining}) below required {required_tokens}"
    return None


def _check_budget_and_latency(
    model: Mapping[str, Any],
    *,
    estimated_cost_usd: float,
    max_cost_usd: float | None,
    max_latency_ms: float | None,
    remaining_budget_usd: float | None,
) -> str | None:
    """Return rejection reason when latency or spend bounds are exceeded."""
    latency = model.get("latency_p95_ms")
    if max_latency_ms is not None and _is_number(latency) and float(latency) > max_latency_ms:
        return f"latency_p95_ms {latency} exceeds limit {max_latency_ms}"
    if max_cost_usd is not None and estimated_cost_usd > max_cost_usd:
        return f"estimated_cost_usd {estimated_cost_usd} exceeds bound {max_cost_usd}"
    if remaining_budget_usd is not None and estimated_cost_usd > remaining_budget_usd:
        return (
            f"estimated_cost_usd {estimated_cost_usd} exceeds "
            f"remaining_budget_usd {remaining_budget_usd}"
        )
    return None


def _slot_quota_headroom(
    model: Mapping[str, Any],
    model_usage: Mapping[str, Any] | None,
    overall_headroom: float,
) -> float:
    """Compute normalized per-slot quota headroom score in [0.0, 1.0]."""
    ratios: list[float] = []
    quota_policy = model.get("quota_policy")
    if isinstance(model_usage, Mapping):
        if str(model_usage.get("health_status", "healthy")) == "degraded":
            ratios.append(0.5)
        rpm_limit = model.get("rpm_limit", 0)
        rem_rpm = model_usage.get("remaining_rpm")
        if _is_number(rpm_limit) and float(rpm_limit) > 0 and _is_number(rem_rpm):
            ratios.append(min(1.0, float(rem_rpm) / float(rpm_limit)))
        tpm_limit = model.get("tpm_limit", 0)
        rem_tpm = model_usage.get("remaining_tpm")
        if _is_number(tpm_limit) and float(tpm_limit) > 0 and _is_number(rem_tpm):
            ratios.append(min(1.0, float(rem_tpm) / float(tpm_limit)))
        if isinstance(quota_policy, Mapping):
            daily_limit = quota_policy.get("daily_token_limit", 0)
            rem_daily = model_usage.get("remaining_daily_tokens")
            if _is_number(daily_limit) and float(daily_limit) > 0 and _is_number(rem_daily):
                ratios.append(min(1.0, float(rem_daily) / float(daily_limit)))

    is_paid = (
        float(model.get("cost_per_1m_input", 0.0)) > 0
        or float(model.get("cost_per_1m_output", 0.0)) > 0
        or (
            isinstance(quota_policy, Mapping)
            and float(quota_policy.get("monthly_budget_usd", 0)) > 0
        )
    )
    if is_paid:
        ratios.append(overall_headroom)
    return max(0.0, min(1.0, *ratios)) if ratios else 1.0
