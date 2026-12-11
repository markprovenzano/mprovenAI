"""Catalog-driven model/handler routing, quota degradation, and shadow evaluation.

Evaluates candidate slots from ``catalogs/models.json`` and policies from
``catalogs/routers.json`` against ``goal_context`` and ``usage_snapshot``
strictly from declarative catalog data with zero hardcoded model or router names.

Focused helpers live under ``mprovenAI.harness.routing_engine`` and stay re-exported here.
"""

from mprovenAI.harness.routing_engine import (
    CONTEXT_TIER_RANK,
    DEFAULT_CONTEXT_TIER_BOUNDS,
    DEFAULT_ESTIMATED_INPUT_TOKENS,
    DEFAULT_ESTIMATED_OUTPUT_TOKENS,
    DEFAULT_OFFLINE_COOLDOWN_SECONDS,
    DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS,
    DEFAULT_SCORING_WEIGHTS,
    MODELS_CATALOG_PATH,
    PRIVACY_TIER_STRICTNESS,
    ROUTERS_CATALOG_PATH,
    TIE_EPSILON,
    apply_usage_snapshot_update,
    estimate_invocation_cost_usd,
    evaluate_shadow_routing,
    load_models_catalog,
    load_routers_catalog,
    resolve_context_tier,
    resolve_router_entry,
    route_from_catalogs,
    select_route,
)

__all__ = [
    "CONTEXT_TIER_RANK",
    "DEFAULT_CONTEXT_TIER_BOUNDS",
    "DEFAULT_ESTIMATED_INPUT_TOKENS",
    "DEFAULT_ESTIMATED_OUTPUT_TOKENS",
    "DEFAULT_OFFLINE_COOLDOWN_SECONDS",
    "DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS",
    "DEFAULT_SCORING_WEIGHTS",
    "MODELS_CATALOG_PATH",
    "PRIVACY_TIER_STRICTNESS",
    "ROUTERS_CATALOG_PATH",
    "TIE_EPSILON",
    "apply_usage_snapshot_update",
    "estimate_invocation_cost_usd",
    "evaluate_shadow_routing",
    "load_models_catalog",
    "load_routers_catalog",
    "resolve_context_tier",
    "resolve_router_entry",
    "route_from_catalogs",
    "select_route",
]
