"""Constant failure-reason and fault-class sets for eval infra-fault classification."""

from __future__ import annotations

NEUTRAL_REWARD_FAULT_CLASSES: frozenset[str] = frozenset(
    {
        "UPSTREAM_ACCESS_GATE",
        "SKIPPED_BY_MODALITY",
        "SKIPPED_POOL_COOLING",
        "SKIPPED_SLOT_TIMEOUT_COOLING",
        "SKIPPED_VARIANT_QUARANTINED",
    }
)
NEUTRAL_REWARD_FAILURE_REASONS: frozenset[str] = frozenset(
    {
        "access_gated",
        "skipped_by_modality",
        "skipped_pool_cooling",
        "skipped_slot_timeout_cooling",
        "skipped_variant_quarantined",
    }
)
TRANSIENT_UPSTREAM_5XX_REASONS: frozenset[str] = frozenset(
    {
        "http_500",
        "http_502",
        "http_503",
        "http_504",
        "service_unavailable",
    }
)
NEUTRAL_INFRA_REWARD_REASONS: frozenset[str] = (
    frozenset(
        {
            "rate_limit_exceeded",
            "provider_timeout",
            "endpoint_unreachable",
        }
    )
    | TRANSIENT_UPSTREAM_5XX_REASONS
)
INFRA_FAILURE_REASONS: frozenset[str] = (
    NEUTRAL_REWARD_FAILURE_REASONS
    | TRANSIENT_UPSTREAM_5XX_REASONS
    | frozenset(
        {
            "rate_limit_exceeded",
            "billing_required",
            "provider_timeout",
            "endpoint_unreachable",
            "model_unavailable",
            "internal_param_error",
            "internal_routing_error",
            "internal_adapter_error",
        }
    )
)
INFRA_FAULT_CLASSES: frozenset[str] = NEUTRAL_REWARD_FAULT_CLASSES | frozenset(
    {
        "UPSTREAM_PROVIDER_FAULT",
        "UPSTREAM_MODEL_DEPRECATED",
        "SKIPPED_BUDGET_CAP",
        "INTERNAL_PARAM",
        "INTERNAL_ROUTING",
        "INTERNAL_ADAPTER",
    }
)
INFRA_BOOL_FLAGS: tuple[str, ...] = (
    "infra_fault",
    "rate_limited",
    "billing_required",
    "dead_model",
    "transient_error",
    "job_timed_out",
    "skipped_pool_cooling",
    "skipped_slot_timeout_cooling",
    "skipped_variant_quarantined",
)
BUDGET_EXEMPT_FAILURE_REASONS: frozenset[str] = (
    NEUTRAL_REWARD_FAILURE_REASONS
    | TRANSIENT_UPSTREAM_5XX_REASONS
    | frozenset(
        {"rate_limit_exceeded", "provider_timeout", "endpoint_unreachable", "billing_required"}
    )
)
BUDGET_EXEMPT_FAULT_CLASSES: frozenset[str] = NEUTRAL_REWARD_FAULT_CLASSES | frozenset(
    {"UPSTREAM_PROVIDER_FAULT"}
)

__all__ = [
    "BUDGET_EXEMPT_FAILURE_REASONS",
    "BUDGET_EXEMPT_FAULT_CLASSES",
    "INFRA_BOOL_FLAGS",
    "INFRA_FAILURE_REASONS",
    "INFRA_FAULT_CLASSES",
    "NEUTRAL_INFRA_REWARD_REASONS",
    "NEUTRAL_REWARD_FAILURE_REASONS",
    "NEUTRAL_REWARD_FAULT_CLASSES",
    "TRANSIENT_UPSTREAM_5XX_REASONS",
]
