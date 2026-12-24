"""Catalog-bounded two-tier income-reach reward shaper and delayed-outcome loader."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import load_catalog_payload

from .normalize import redact_event
from .paths import catalogs_write_guard

DEFAULT_INCOME_REACH_POLICY: dict[str, Any] = {
    "policy_version": "0.1.0",
    "min_reward": -10.0,
    "max_reward": 100.0,
    "max_weight_delta": 0.15,
    "potential_proxy_bounds": {
        "max_reach_proxy": 100.0,
        "max_conversion_proxy": 0.1,
        "max_value_usd": 10.0,
        "latency_budget_ms": 5000,
        "skill_lift_bonus_weight": 0.25,
    },
    "actual_outcome_weights": {
        "github_star_usd": 1.0,
        "github_fork_usd": 2.5,
        "x_engagement_usd": 0.1,
        "digital_product_sale_multiplier": 1.0,
        "grant_contract_win_multiplier": 0.5,
    },
    "tier_blend_weights": {
        "potential_weight": 0.4,
        "actual_weight": 0.6,
    },
    "min_samples_for_calibration": 3,
    "default_propensity_floor": 0.05,
}


def _num(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _extract_catalog_policy(
    catalog_path: Path, collection_key: str, *, prefer_active: bool
) -> Mapping[str, Any]:
    payload, err = load_catalog_payload(catalog_path)
    if err is not None or not isinstance(payload, Mapping):
        return {}
    entries = payload.get(collection_key)
    if not isinstance(entries, list):
        return {}
    fallback: Mapping[str, Any] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        policy = entry.get("income_reach_reward_policy")
        if not isinstance(policy, Mapping):
            continue
        if not fallback:
            fallback = policy
        if not prefer_active or str(entry.get("status") or "").strip() == "active":
            return policy
    return fallback


def _merge_subdict(defaults: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(defaults)
    for key, val in override.items():
        if key in merged and val is not None:
            merged[key] = val
    return merged


def load_income_reach_policy(catalogs_dir: Path | None = None) -> dict[str, Any]:
    """Load and tighten income-reach reward bounds from telemetry and routers catalogs."""
    root = catalogs_dir or Path("catalogs")
    tel = _extract_catalog_policy(root / "telemetry.json", "telemetry", prefer_active=True)
    router = _extract_catalog_policy(root / "routers.json", "routers", prefer_active=False)
    defaults = DEFAULT_INCOME_REACH_POLICY
    min_vals = [_num(defaults["min_reward"])]
    max_vals = [_num(defaults["max_reward"])]
    delta_vals = [_num(defaults["max_weight_delta"])]
    for src in (tel, router):
        if "min_reward" in src:
            min_vals.append(_num(src["min_reward"]))
        if "max_reward" in src:
            max_vals.append(_num(src["max_reward"]))
        if "max_weight_delta" in src:
            delta_vals.append(_clamp(_num(src["max_weight_delta"]), 0.0, 1.0))
    min_reward, max_reward = max(min_vals), min(max_vals)
    if min_reward > max_reward:
        raise ValueError(f"invalid income-reach reward bounds: {min_reward} > {max_reward}")
    return {
        "policy_version": str(
            tel.get("policy_version") or router.get("policy_version") or defaults["policy_version"]
        ),
        "min_reward": min_reward,
        "max_reward": max_reward,
        "max_weight_delta": min(delta_vals),
        "potential_proxy_bounds": _merge_subdict(
            defaults["potential_proxy_bounds"], _map(tel.get("potential_proxy_bounds"))
        ),
        "actual_outcome_weights": _merge_subdict(
            defaults["actual_outcome_weights"], _map(tel.get("actual_outcome_weights"))
        ),
        "tier_blend_weights": _merge_subdict(
            defaults["tier_blend_weights"], _map(tel.get("tier_blend_weights"))
        ),
        "min_samples_for_calibration": max(
            1, int(tel.get("min_samples_for_calibration", defaults["min_samples_for_calibration"]))
        ),
        "default_propensity_floor": _clamp(
            _num(tel.get("default_propensity_floor", defaults["default_propensity_floor"]), 0.05),
            0.0,
            1.0,
        ),
    }


def _filter_mapping_items(items: Sequence[Any]) -> tuple[list[Mapping[str, Any]], int]:
    valid = [item for item in items if isinstance(item, Mapping)]
    return valid, len(items) - len(valid)


def _parse_json_outcomes(raw_text: str) -> tuple[list[Mapping[str, Any]], int]:
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError:
        return [], 1
    if isinstance(parsed, list):
        return _filter_mapping_items(parsed)
    if isinstance(parsed, Mapping) and isinstance(parsed.get("outcomes"), list):
        return _filter_mapping_items(parsed["outcomes"])
    return ([parsed], 0) if isinstance(parsed, Mapping) else ([], 1)


def _parse_jsonl_outcomes(raw_text: str) -> tuple[list[Mapping[str, Any]], int]:
    records: list[Mapping[str, Any]] = []
    malformed = 0
    for raw_line in raw_text.splitlines():
        if not (line := raw_line.strip()):
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if isinstance(parsed, Mapping):
            records.append(parsed)
        else:
            malformed += 1
    return records, malformed


def _parse_outcome_text(raw_text: str, *, suffix: str) -> tuple[list[Mapping[str, Any]], int]:
    return _parse_json_outcomes(raw_text) if suffix == ".json" else _parse_jsonl_outcomes(raw_text)


def load_reach_outcomes(
    path: Path | str,
    *,
    catalogs_dir: Path | None = None,
    require_exists: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Load and fail-closed redact delayed actual-outcome JSON/JSONL records."""
    safe_path = catalogs_write_guard(path, catalogs_dir=catalogs_dir)
    if not safe_path.is_file():
        if require_exists:
            raise FileNotFoundError(f"reach outcomes path not found: {safe_path}")
        return [], 0
    raw_records, malformed = _parse_outcome_text(
        safe_path.read_text(encoding="utf-8"), suffix=safe_path.suffix.lower()
    )
    redacted_rows: list[dict[str, Any]] = []
    for record in raw_records:
        try:
            redacted_rows.append(redact_event(record))
        except ValueError:
            malformed += 1
    return redacted_rows, malformed


def compute_potential_income_ev(
    slot_metrics: Mapping[str, Any], policy: Mapping[str, Any]
) -> dict[str, Any]:
    """Compute Tier-1 bounded potential-income proxy EV from warehouse slot metrics."""
    bounds = _map(policy.get("potential_proxy_bounds"))
    min_r = _num(policy.get("min_reward"), -10.0)
    max_r = _num(policy.get("max_reward"), 100.0)
    max_reach = max(0.0, _num(bounds.get("max_reach_proxy"), 100.0))
    max_conv = _clamp(_num(bounds.get("max_conversion_proxy"), 0.1), 0.0, 1.0)
    max_val = max(0.0, _num(bounds.get("max_value_usd"), 10.0))
    lat_budget = max(1.0, _num(bounds.get("latency_budget_ms"), 5000.0))
    lift_weight = _clamp(_num(bounds.get("skill_lift_bonus_weight"), 0.25), 0.0, 1.0)

    pass_rate = _clamp(_num(slot_metrics.get("pass_rate"), 0.0), 0.0, 1.0)
    avg_latency = max(0.0, _num(slot_metrics.get("avg_latency_ms"), 0.0))
    trials = max(1, int(slot_metrics.get("trial_count") or 1))
    total_cost = max(0.0, _num(slot_metrics.get("total_cost_usd"), 0.0))
    compute_cost = (
        max(0.0, _num(slot_metrics.get("compute_cost_usd"), 0.0))
        if "compute_cost_usd" in slot_metrics
        else total_cost / trials
    )
    raw_lift = slot_metrics.get("avg_skill_lift_delta")
    skill_lift = None if raw_lift is None else _clamp(_num(raw_lift, 0.0), -1.0, 1.0)
    lat_factor = min(1.0, lat_budget / avg_latency) if avg_latency > 0.0 else 1.0

    reach_proxy = (
        _clamp(_num(slot_metrics["reach_proxy"]), 0.0, max_reach)
        if "reach_proxy" in slot_metrics
        else pass_rate * lat_factor * max_reach
    )
    lift_boost = lift_weight * max(0.0, skill_lift or 0.0)
    conversion_proxy = (
        _clamp(_num(slot_metrics["conversion_proxy"]), 0.0, max_conv)
        if "conversion_proxy" in slot_metrics
        else _clamp((pass_rate + lift_boost) * max_conv, 0.0, max_conv)
    )
    value_usd = (
        _clamp(_num(slot_metrics["value_usd"]), 0.0, max_val)
        if "value_usd" in slot_metrics
        else max_val
    )
    raw_ev = (reach_proxy * conversion_proxy * value_usd) - compute_cost
    clamped_ev = _clamp(raw_ev, min_r, max_r)
    return {
        "reach_proxy": round(reach_proxy, 6),
        "conversion_proxy": round(conversion_proxy, 6),
        "value_usd": round(value_usd, 6),
        "compute_cost_usd": round(compute_cost, 6),
        "skill_lift_delta": None if skill_lift is None else round(skill_lift, 6),
        "raw_potential_ev_usd": round(raw_ev, 6),
        "potential_ev_usd": round(clamped_ev, 6),
        "clamped": clamped_ev != raw_ev,
    }


def compute_actual_outcome_value(
    outcomes: Sequence[Mapping[str, Any]], policy: Mapping[str, Any]
) -> dict[str, Any]:
    """Compute Tier-2 bounded delayed actual-outcome value from redacted records."""
    weights = _map(policy.get("actual_outcome_weights"))
    min_r = _num(policy.get("min_reward"), -10.0)
    max_r = _num(policy.get("max_reward"), 100.0)
    field_specs = (
        ("github_stars", "github_star_usd", "github_stars"),
        ("github_forks", "github_fork_usd", "github_forks"),
        ("x_engagements", "x_engagement_usd", "x_engagement"),
        ("x_engagement", "x_engagement_usd", "x_engagement"),
        ("digital_product_sales_usd", "digital_product_sale_multiplier", "digital_product_sales"),
        ("grant_contract_wins_usd", "grant_contract_win_multiplier", "grant_contract_wins"),
    )
    raw_total = 0.0
    sources: set[str] = set()
    for row in outcomes:
        explicit_src = str(row.get("outcome_type") or row.get("source") or "").strip()
        if explicit_src:
            sources.add(explicit_src)
        for field_key, weight_key, source_tag in field_specs:
            qty = max(0.0, _num(row.get(field_key), 0.0))
            if qty > 0.0:
                raw_total += qty * max(0.0, _num(weights.get(weight_key), 0.0))
                sources.add(source_tag)
    clamped = _clamp(raw_total, min_r, max_r)
    return {
        "outcome_count": len(outcomes),
        "outcome_sources": sorted(sources),
        "raw_actual_outcome_usd": round(raw_total, 6),
        "actual_outcome_usd": round(clamped, 6),
        "clamped": clamped != raw_total,
    }


def shape_income_reach_reward(
    slot_metrics: Mapping[str, Any],
    outcomes: Sequence[Mapping[str, Any]],
    policy: Mapping[str, Any],
    *,
    prior_weight: float = 0.5,
    propensity_score: float = 1.0,
) -> dict[str, Any]:
    """Blend Tier-1 potential EV and Tier-2 actual outcomes within catalog safety bounds."""
    min_r = _num(policy.get("min_reward"), -10.0)
    max_r = _num(policy.get("max_reward"), 100.0)
    max_delta = _clamp(_num(policy.get("max_weight_delta"), 0.15), 0.0, 1.0)
    prop_floor = _clamp(_num(policy.get("default_propensity_floor"), 0.05), 0.0, 1.0)
    blend = _map(policy.get("tier_blend_weights"))
    w_pot = max(0.0, _num(blend.get("potential_weight"), 0.4))
    w_act = max(0.0, _num(blend.get("actual_weight"), 0.6))

    tier1 = compute_potential_income_ev(slot_metrics, policy)
    tier2 = compute_actual_outcome_value(outcomes, policy)
    if tier2["outcome_count"] > 0 and (w_pot + w_act) > 0.0:
        blended_num = w_pot * tier1["potential_ev_usd"] + w_act * tier2["actual_outcome_usd"]
        raw_shaped = blended_num / (w_pot + w_act)
    else:
        raw_shaped = tier1["potential_ev_usd"]
    shaped = _clamp(raw_shaped, min_r, max_r)
    bounded_clamped = (shaped != raw_shaped) or bool(tier1["clamped"]) or bool(tier2["clamped"])

    span = max(1e-9, max_r - min_r)
    target_weight = _clamp((shaped - min_r) / span, 0.0, 1.0)
    clean_prior = _clamp(_num(prior_weight, 0.5), 0.0, 1.0)
    weight_delta = _clamp(target_weight - clean_prior, -max_delta, max_delta)
    calibrated_weight = _clamp(clean_prior + weight_delta, 0.0, 1.0)
    propensity = _clamp(_num(propensity_score, 1.0), prop_floor, 1.0)

    return {
        "prior_weight": round(clean_prior, 6),
        "target_weight": round(target_weight, 6),
        "weight_delta": round(weight_delta, 6),
        "calibrated_weight": round(calibrated_weight, 6),
        "outcome_count": tier2["outcome_count"],
        "income_reach_reward": {
            "potential_ev_usd": tier1["potential_ev_usd"],
            "actual_outcome_usd": tier2["actual_outcome_usd"],
            "compute_cost_usd": tier1["compute_cost_usd"],
            "reach_proxy": tier1["reach_proxy"],
            "conversion_proxy": tier1["conversion_proxy"],
            "value_usd": tier1["value_usd"],
            "skill_lift_delta": tier1["skill_lift_delta"],
            "shaped_reward": round(shaped, 6),
            "min_reward": round(min_r, 6),
            "max_reward": round(max_r, 6),
            "max_weight_delta": round(max_delta, 6),
            "propensity_score": round(propensity, 6),
            "bounded_clamped": bounded_clamped,
            "outcome_sources": tier2["outcome_sources"],
            "policy_version": str(policy.get("policy_version") or "0.1.0"),
        },
    }
