"""Catalog-driven model/handler routing, quota degradation, and shadow evaluation.

Evaluates candidate slots from ``catalogs/models.json`` and policies from
``catalogs/routers.json`` against ``goal_context`` and ``usage_snapshot``
strictly from declarative catalog data with zero hardcoded model or router names.
"""

import json
import math
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime, timedelta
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


def _compute_usage_headroom_ratio(usage_snapshot: Mapping[str, Any] | None) -> float:
    """Compute normalized remaining quota headroom ratio in [0.0, 1.0]."""
    if not isinstance(usage_snapshot, Mapping):
        return 1.0
    explicit = usage_snapshot.get("quota_headroom_ratio")
    if _is_number(explicit):
        return max(0.0, min(1.0, float(explicit)))
    remaining = usage_snapshot.get("remaining_budget_usd")
    period = usage_snapshot.get("period_budget_usd")
    if _is_number(remaining) and _is_number(period) and float(period) > 0:
        return max(0.0, min(1.0, float(remaining) / float(period)))
    return 1.0


def _index_usage_models(
    usage_snapshot: Mapping[str, Any] | None,
) -> dict[str, Mapping[str, Any]]:
    """Index per-slot usage readings by ``model_id``."""
    if not isinstance(usage_snapshot, Mapping):
        return {}
    raw = usage_snapshot.get("models")
    if not isinstance(raw, list):
        return {}
    indexed: dict[str, Mapping[str, Any]] = {}
    for entry in raw:
        if isinstance(entry, Mapping):
            model_id = entry.get("model_id")
            if isinstance(model_id, str) and model_id.strip():
                indexed[model_id.strip()] = entry
    return indexed


def _parse_utc_timestamp(value: Any) -> datetime:
    """Parse an ISO-8601 UTC timestamp string or default to current UTC time."""
    if isinstance(value, str) and value.strip():
        cleaned = value.strip()
        if cleaned.endswith("Z"):
            cleaned = f"{cleaned[:-1]}+00:00"
        try:
            parsed = datetime.fromisoformat(cleaned)
            return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        except ValueError:
            pass
    return datetime.now(UTC)


def _format_utc_timestamp(moment: datetime) -> str:
    """Format a timezone-aware datetime into ISO-8601 UTC string with trailing Z."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clone_usage_snapshot(
    usage_snapshot: Mapping[str, Any] | None,
    *,
    now_iso: str,
) -> dict[str, Any]:
    """Return an isolated schema-valid copy of ``usage_snapshot`` without mutating caller input."""
    if not isinstance(usage_snapshot, Mapping):
        return {
            "snapshot_at_utc": now_iso,
            "scope": "workspace",
            "remaining_budget_usd": 0.0,
            "period_budget_usd": 0.0,
            "quota_headroom_ratio": 1.0,
            "models": [],
            "schema_maturity": "provisional",
        }
    raw_models = usage_snapshot.get("models")
    cloned_models = (
        [dict(entry) for entry in raw_models if isinstance(entry, Mapping)]
        if isinstance(raw_models, list)
        else []
    )
    cloned: dict[str, Any] = {
        **usage_snapshot,
        "snapshot_at_utc": str(usage_snapshot.get("snapshot_at_utc") or now_iso),
        "scope": str(usage_snapshot.get("scope") or "workspace"),
        "remaining_budget_usd": float(usage_snapshot.get("remaining_budget_usd", 0.0)),
        "period_budget_usd": float(usage_snapshot.get("period_budget_usd", 0.0)),
        "models": cloned_models,
    }
    return cloned


def _find_or_create_slot_entry(
    models_list: list[dict[str, Any]],
    model_id: str,
) -> dict[str, Any]:
    """Locate an existing per-slot usage dict by ``model_id`` or append a healthy entry."""
    for entry in models_list:
        if str(entry.get("model_id", "")).strip() == model_id:
            return entry
    created: dict[str, Any] = {"model_id": model_id, "health_status": "healthy"}
    models_list.append(created)
    return created


def _apply_slot_failure_update(
    slot: dict[str, Any],
    *,
    failure_id: str,
    policy: Mapping[str, Any],
    now_dt: datetime,
    retry_after_seconds: int | None,
) -> None:
    """Update a single slot's health and cooldown metadata from a catalog failure_id."""
    if failure_id == "rate_limit_exceeded":
        slot["health_status"] = "rate_limited"
        slot["remaining_rpm"] = 0
        default_cd = max(
            0,
            int(policy.get("rate_limit_cooldown_seconds", DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS)),
        )
        cooldown_sec = (
            retry_after_seconds
            if (_is_non_negative_int(retry_after_seconds) and retry_after_seconds > 0)
            else default_cd
        )
        if cooldown_sec > 0:
            slot["cooldown_until_utc"] = _format_utc_timestamp(
                now_dt + timedelta(seconds=cooldown_sec)
            )
        return

    offline_cd = max(
        0,
        int(policy.get("offline_cooldown_seconds", DEFAULT_OFFLINE_COOLDOWN_SECONDS)),
    )
    if failure_id == "provider_timeout" and bool(policy.get("mark_degraded_on_timeout", True)):
        slot["health_status"] = "degraded"
        return

    slot["health_status"] = "unavailable"
    if offline_cd > 0:
        slot["cooldown_until_utc"] = _format_utc_timestamp(now_dt + timedelta(seconds=offline_cd))


def _apply_slot_success_update(
    snapshot: dict[str, Any],
    slot: dict[str, Any],
    *,
    input_tokens: int,
    output_tokens: int,
    cost_usd: float,
) -> None:
    """Update slot health, token counters, and remaining budget after a successful invocation."""
    slot["health_status"] = "healthy"
    slot["cooldown_until_utc"] = None
    if _is_non_negative_int(slot.get("remaining_rpm")):
        slot["remaining_rpm"] = max(0, int(slot["remaining_rpm"]) - 1)
    total_tokens = max(0, int(input_tokens)) + max(0, int(output_tokens))
    if total_tokens > 0:
        for field_name in ("remaining_tpm", "remaining_daily_tokens"):
            current = slot.get(field_name)
            if _is_non_negative_int(current):
                slot[field_name] = max(0, int(current) - total_tokens)
    if cost_usd > 0 and _is_number(snapshot.get("remaining_budget_usd")):
        remaining = round(max(0.0, float(snapshot["remaining_budget_usd"]) - float(cost_usd)), 8)
        snapshot["remaining_budget_usd"] = remaining
        period = snapshot.get("period_budget_usd")
        if _is_number(period) and float(period) > 0:
            snapshot["quota_headroom_ratio"] = round(
                max(0.0, min(1.0, remaining / float(period))),
                6,
            )


def apply_usage_snapshot_update(  # noqa: PLR0913
    usage_snapshot: Mapping[str, Any] | None,
    *,
    model_id: str,
    failure_id: str | None = None,
    usage_update_policy: Mapping[str, Any] | None = None,
    now_utc: str | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cost_usd: float = 0.0,
    retry_after_seconds: int | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Apply catalog-driven live health/quota updates to a cloned ``usage_snapshot``."""
    clean_model_id = model_id.strip() if isinstance(model_id, str) else ""
    policy = usage_update_policy if isinstance(usage_update_policy, Mapping) else {}
    mode = str(policy.get("mode", "none")).strip().lower()
    now_dt = (
        _parse_utc_timestamp(now_utc)
        if now_utc is not None
        else (
            _parse_utc_timestamp(usage_snapshot.get("snapshot_at_utc"))
            if isinstance(usage_snapshot, Mapping)
            and isinstance(usage_snapshot.get("snapshot_at_utc"), str)
            and str(usage_snapshot.get("snapshot_at_utc")).strip()
            else datetime.now(UTC)
        )
    )
    now_iso = _format_utc_timestamp(now_dt)

    if mode == "none" or not clean_model_id:
        if usage_snapshot is None:
            return None, False
        return _clone_usage_snapshot(usage_snapshot, now_iso=now_iso), False

    updated = _clone_usage_snapshot(usage_snapshot, now_iso=now_iso)
    if now_utc is not None:
        updated["snapshot_at_utc"] = now_iso
    models_list: list[dict[str, Any]] = updated["models"]
    slot = _find_or_create_slot_entry(models_list, clean_model_id)
    clean_failure = failure_id.strip() if isinstance(failure_id, str) and failure_id.strip() else ""
    if clean_failure:
        _apply_slot_failure_update(
            slot,
            failure_id=clean_failure,
            policy=policy,
            now_dt=now_dt,
            retry_after_seconds=retry_after_seconds,
        )
    else:
        _apply_slot_success_update(
            updated,
            slot,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd,
        )
    return updated, True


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


def _extract_requested_delegation_tier(goal: Mapping[str, Any] | None) -> str | None:
    """Extract optional requested ``delegation_tier`` string from ``goal``."""
    if not isinstance(goal, Mapping):
        return None
    raw = goal.get("delegation_tier")
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def _is_local_model_slot(model: Mapping[str, Any]) -> bool:
    """Return True when a cataloged model slot executes on a local endpoint."""
    if str(model.get("privacy_tier", "")).strip() == "local_only":
        return True
    if str(model.get("tier", "")).strip() == "local":
        return True
    profile = model.get("onboarding_profile")
    return (
        isinstance(profile, Mapping)
        and str(profile.get("deployment_mode", "")).strip() == "local_endpoint"
    )


def _check_delegation_tier_policy(
    model: Mapping[str, Any],
    requested_tier: str | None,
    router: Mapping[str, Any],
) -> str | None:
    """Enforce strict ``delegation_tier`` matching when enabled on ``router.delegation_policy``."""
    if requested_tier is None:
        return None
    policy = router.get("delegation_policy")
    if not isinstance(policy, Mapping) or policy.get("enforce_strict_tier") is not True:
        return None
    slot_tier = str(model.get("delegation_tier", "")).strip()
    if slot_tier != requested_tier:
        return f"delegation_tier {slot_tier or 'unspecified'} differs from strict {requested_tier}"
    return None


def _normalize_prefer_local_tiers(delegation_policy: Mapping[str, Any]) -> set[str]:
    """Extract normalized ``prefer_local_for_tiers`` strings from ``delegation_policy``."""
    raw = delegation_policy.get("prefer_local_for_tiers")
    if not isinstance(raw, list):
        return set()
    return {str(item).strip() for item in raw if isinstance(item, str) and item.strip()}


def _expand_single_tier(
    tier: str,
    fallback_map: Mapping[str, Any] | None,
    *,
    strict: bool,
) -> list[str]:
    """Return ordered fallback tier list for one delegation tier."""
    if strict or not isinstance(fallback_map, Mapping):
        return [tier]
    raw_chain = fallback_map.get(tier)
    if not isinstance(raw_chain, list) or not raw_chain:
        return [tier]
    return [tier, *(str(item).strip() for item in raw_chain if str(item).strip())]


def _expand_delegation_tier_order(
    seed_tiers: Sequence[str],
    delegation_policy: Mapping[str, Any] | None,
) -> tuple[list[str], set[str]]:
    """Expand seed delegation tiers along declarative ``delegation_policy`` fallback order."""
    policy = delegation_policy if isinstance(delegation_policy, Mapping) else {}
    strict = policy.get("enforce_strict_tier") is True
    raw_map = policy.get("tier_fallback_order")
    fallback_map = raw_map if isinstance(raw_map, Mapping) else None
    prefer_local = _normalize_prefer_local_tiers(policy)

    ordered: list[str] = []
    for raw_tier in seed_tiers:
        tier = str(raw_tier).strip()
        if not tier:
            continue
        for candidate in _expand_single_tier(tier, fallback_map, strict=strict):
            if candidate not in ordered:
                ordered.append(candidate)
    return ordered, prefer_local


def _order_tier_models(
    models: Sequence[Mapping[str, Any]],
    tier: str,
    *,
    prefer_local: bool,
) -> list[str]:
    """Return model_id strings matching ``tier``, placing local slots first when preferred."""
    matched = [m for m in models if str(m.get("delegation_tier", "")).strip() == tier]
    if prefer_local:
        matched = [
            *[m for m in matched if _is_local_model_slot(m)],
            *[m for m in matched if not _is_local_model_slot(m)],
        ]
    return [str(m["model_id"]).strip() for m in matched if str(m.get("model_id", "")).strip()]


def _slots_for_delegation_tiers(
    seed_tiers: Sequence[str],
    models: Sequence[Mapping[str, Any]],
    delegation_policy: Mapping[str, Any] | None,
) -> list[str]:
    """Discover cataloged model_id slots matching ``seed_tiers`` with local-first ordering."""
    ordered_tiers, prefer_local = _expand_delegation_tier_order(seed_tiers, delegation_policy)
    discovered: list[str] = []
    for tier in ordered_tiers:
        for slot_id in _order_tier_models(models, tier, prefer_local=tier in prefer_local):
            if slot_id not in discovered:
                discovered.append(slot_id)
    return discovered


def _rule_matches(
    rule: Mapping[str, Any],
    *,
    complexity: str,
    task_priority: str,
    context_tier: str,
    delegation_tier: str | None = None,
) -> bool:
    """Return True when all declared predicates on a router selection rule match."""
    checks: tuple[tuple[str, str | None], ...] = (
        ("when_complexity", complexity),
        ("when_priority", task_priority),
        ("when_context_tier", context_tier),
        ("when_delegation_tier", delegation_tier),
    )
    for key, actual in checks:
        allowed = rule.get(key)
        if isinstance(allowed, list) and allowed and (actual is None or actual not in allowed):
            return False
    return True


def _expand_fallback_targets(
    seed_ids: Sequence[str],
    models_by_id: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Expand seed target_slots along acyclic catalog ``fallback_chain`` edges."""
    ordered: list[str] = []
    visited: set[str] = set()
    queue: list[str] = [str(item).strip() for item in seed_ids if isinstance(item, str)]
    while queue:
        current = queue.pop(0)
        if not current or current in visited:
            continue
        visited.add(current)
        ordered.append(current)
        entry = models_by_id.get(current)
        if entry is None:
            continue
        fallbacks = entry.get("fallback_chain", [])
        if isinstance(fallbacks, list):
            for fb in fallbacks:
                if isinstance(fb, str) and fb.strip() and fb.strip() not in visited:
                    queue.append(fb.strip())
    return ordered


def _combine_rule_target_slots(
    rule: Mapping[str, Any],
    *,
    models: Sequence[Mapping[str, Any]],
    models_by_id: Mapping[str, Mapping[str, Any]],
    delegation_policy: Mapping[str, Any] | None,
) -> list[str]:
    """Merge explicit ``target_slots`` and ``target_delegation_tiers`` then expand fallbacks."""
    targets = rule.get("target_slots", [])
    seed_slots = [str(s) for s in targets] if isinstance(targets, list) else []
    raw_tiers = rule.get("target_delegation_tiers", [])
    tier_slots = (
        _slots_for_delegation_tiers(raw_tiers, models, delegation_policy)
        if isinstance(raw_tiers, list) and raw_tiers
        else []
    )
    combined = list(dict.fromkeys([*seed_slots, *tier_slots]))
    return _expand_fallback_targets(combined, models_by_id)


def _match_selection_rules(  # noqa: PLR0913
    router: Mapping[str, Any],
    *,
    complexity: str,
    task_priority: str,
    context_tier: str,
    models_by_id: Mapping[str, Mapping[str, Any]],
    models: Sequence[Mapping[str, Any]] = (),
    delegation_tier: str | None = None,
) -> tuple[str | None, list[str]]:
    """Evaluate router selection_rules in priority_order returning (rule_id, ordered_slots)."""
    delegation_policy = router.get("delegation_policy")
    raw_rules = router.get("selection_rules")
    sorted_rules = (
        sorted(
            (rule for rule in raw_rules if isinstance(rule, Mapping)),
            key=lambda item: int(item.get("priority_order", 9999)),
        )
        if isinstance(raw_rules, list)
        else []
    )
    for rule in sorted_rules:
        if _rule_matches(
            rule,
            complexity=complexity,
            task_priority=task_priority,
            context_tier=context_tier,
            delegation_tier=delegation_tier,
        ):
            expanded = _combine_rule_target_slots(
                rule,
                models=models,
                models_by_id=models_by_id,
                delegation_policy=delegation_policy,
            )
            return str(rule.get("rule_id", "matched_rule")), expanded
    if delegation_tier is not None:
        tier_slots = _slots_for_delegation_tiers([delegation_tier], models, delegation_policy)
        if tier_slots:
            return (
                f"delegation_tier:{delegation_tier}",
                _expand_fallback_targets(tier_slots, models_by_id),
            )
    return None, []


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
