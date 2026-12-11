"""Catalog paths, tier tables, and defensive model/router catalog loaders.

Shared numeric defaults and type guards stay free of hardcoded model or router identifiers.
"""

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, TypeGuard

MODELS_CATALOG_PATH = Path("catalogs/models.json")
ROUTERS_CATALOG_PATH = Path("catalogs/routers.json")

CONTEXT_TIER_RANK: dict[str, int] = {
    "small": 0,
    "medium": 1,
    "large": 2,
    "extended": 3,
}

PRIVACY_TIER_STRICTNESS: dict[str, int] = {
    "cloud_standard": 0,
    "cloud_zero_retention": 1,
    "vpc_isolated": 2,
    "local_only": 3,
}

DEFAULT_SCORING_WEIGHTS: dict[str, float] = {
    "quality": 0.35,
    "cost": 0.2,
    "latency": 0.15,
    "quota_headroom": 0.15,
    "rl_prior": 0.15,
}

DEFAULT_CONTEXT_TIER_BOUNDS: dict[str, int] = {
    "small_max_tokens": 8192,
    "medium_max_tokens": 32768,
    "large_max_tokens": 200000,
}

DEFAULT_ESTIMATED_INPUT_TOKENS = 1024
DEFAULT_ESTIMATED_OUTPUT_TOKENS = 512
DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS = 60
DEFAULT_OFFLINE_COOLDOWN_SECONDS = 30
TIE_EPSILON = 1e-6


def _load_json_dict(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Defensively read a UTF-8 JSON object from disk without raising exceptions."""
    if not path.is_file():
        return None, f"catalog file missing: {path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"malformed or unreadable JSON ({path}): {exc}"
    if not isinstance(data, dict):
        return None, f"expected JSON object at root ({path})"
    return data, None


def _is_number(value: Any) -> TypeGuard[int | float]:
    """Return True when ``value`` is an int or float excluding booleans."""
    return isinstance(value, int | float) and not isinstance(value, bool)


def _is_non_negative_int(value: Any) -> TypeGuard[int]:
    """Return True when ``value`` is a non-negative integer excluding booleans."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def load_models_catalog(
    path: Path = MODELS_CATALOG_PATH,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Defensively load cataloged model entries from ``catalogs/models.json``."""
    data, load_error = _load_json_dict(path)
    if load_error is not None or data is None:
        return [], [load_error or f"unable to load {path}"]
    raw_models = data.get("models")
    if not isinstance(raw_models, list):
        return [], [f"{path}: missing or invalid 'models' array"]

    models: list[dict[str, Any]] = []
    errors: list[str] = []
    for index, entry in enumerate(raw_models):
        if not isinstance(entry, dict):
            errors.append(f"{path}: models[{index}] expected JSON object")
            continue
        model_id = entry.get("model_id")
        if not isinstance(model_id, str) or not model_id.strip():
            errors.append(f"{path}: models[{index}] missing valid model_id")
            continue
        models.append(entry)
    return models, errors


def load_routers_catalog(
    path: Path = ROUTERS_CATALOG_PATH,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Defensively load cataloged router entries from ``catalogs/routers.json``."""
    data, load_error = _load_json_dict(path)
    if load_error is not None or data is None:
        return [], [load_error or f"unable to load {path}"]
    raw_routers = data.get("routers")
    if not isinstance(raw_routers, list):
        return [], [f"{path}: missing or invalid 'routers' array"]

    routers: list[dict[str, Any]] = []
    errors: list[str] = []
    for index, entry in enumerate(raw_routers):
        if not isinstance(entry, dict):
            errors.append(f"{path}: routers[{index}] expected JSON object")
            continue
        router_id = entry.get("router_id")
        if not isinstance(router_id, str) or not router_id.strip():
            errors.append(f"{path}: routers[{index}] missing valid router_id")
            continue
        routers.append(entry)
    return routers, errors


def resolve_router_entry(
    routers: Sequence[Mapping[str, Any]],
    router_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve a router entry by explicit ``router_id`` or select the first active entry."""
    if router_id is not None:
        cleaned = router_id.strip()
        if not cleaned:
            return None, "invalid router_id: expected non-blank string"
        for entry in routers:
            if str(entry.get("router_id", "")).strip() == cleaned:
                return dict(entry), None
        return None, f"router missing from catalog: {cleaned}"

    for entry in routers:
        if entry.get("status") == "active":
            return dict(entry), None
    return None, "zero active routers available in catalog"


def _tier_from_tokens(tokens: int, bounds: Mapping[str, Any]) -> str:
    """Classify an input token count into small, medium, large, or extended tier."""
    small_max = int(bounds.get("small_max_tokens", DEFAULT_CONTEXT_TIER_BOUNDS["small_max_tokens"]))
    medium_max = int(
        bounds.get("medium_max_tokens", DEFAULT_CONTEXT_TIER_BOUNDS["medium_max_tokens"])
    )
    large_max = int(bounds.get("large_max_tokens", DEFAULT_CONTEXT_TIER_BOUNDS["large_max_tokens"]))
    if tokens <= small_max:
        return "small"
    if tokens <= medium_max:
        return "medium"
    if tokens <= large_max:
        return "large"
    return "extended"


def resolve_context_tier(
    router: Mapping[str, Any],
    goal: Mapping[str, Any] | None = None,
    *,
    estimated_input_tokens: int | None = None,
) -> str:
    """Resolve required context tier from ``goal`` hint and token-budget bounds."""
    bounds = router.get("context_tier_bounds")
    resolved_bounds: Mapping[str, Any] = (
        bounds if isinstance(bounds, Mapping) else DEFAULT_CONTEXT_TIER_BOUNDS
    )
    hint_tier = "small"
    if isinstance(goal, Mapping):
        raw_hint = goal.get("context_tier_hint")
        if isinstance(raw_hint, str) and raw_hint.strip() in CONTEXT_TIER_RANK:
            hint_tier = raw_hint.strip()

    token_count = estimated_input_tokens
    if token_count is None and isinstance(goal, Mapping):
        raw_tokens = goal.get("estimated_input_tokens")
        if _is_non_negative_int(raw_tokens):
            token_count = int(raw_tokens)

    if token_count is None:
        return hint_tier
    token_tier = _tier_from_tokens(token_count, resolved_bounds)
    return (
        token_tier if CONTEXT_TIER_RANK[token_tier] >= CONTEXT_TIER_RANK[hint_tier] else hint_tier
    )


def estimate_invocation_cost_usd(
    model: Mapping[str, Any],
    *,
    estimated_input_tokens: int = DEFAULT_ESTIMATED_INPUT_TOKENS,
    estimated_output_tokens: int = DEFAULT_ESTIMATED_OUTPUT_TOKENS,
) -> float:
    """Estimate single-microstep inference spend in US dollars from catalog pricing."""
    in_price = float(model.get("cost_per_1m_input", 0.0))
    out_price = float(model.get("cost_per_1m_output", 0.0))
    max_out = int(model.get("max_output_tokens", estimated_output_tokens))
    bounded_out = min(max(0, estimated_output_tokens), max(1, max_out))
    bounded_in = max(0, estimated_input_tokens)
    cost = (bounded_in * in_price + bounded_out * out_price) / 1_000_000.0
    return round(max(0.0, cost), 8)
