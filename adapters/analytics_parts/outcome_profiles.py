"""Declarative Eval Lab vs. Work Mode outcome profile resolution and row scoring."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import load_catalog_payload

DEFAULT_OUTCOME_PROFILES: dict[str, dict[str, Any]] = {
    "off": {
        "enabled": False,
        "description": "Eval Lab pure technical evaluation skipping Tier-2 delayed outcomes.",
        "outcome_metric_weights": {},
    },
    "engineering_velocity": {
        "enabled": True,
        "description": "Work Mode profile weighting merged PRs, resolved issues, and tasks.",
        "outcome_metric_weights": {
            "merged_prs": 5.0,
            "resolved_issues": 3.0,
            "verified_tasks": 2.0,
            "docs_updates": 1.0,
        },
    },
    "creator_income_reach": {
        "enabled": True,
        "description": "Optional Work Mode profile weighting open-source reach and revenue.",
        "outcome_metric_weights": {
            "github_star_usd": 1.0,
            "github_fork_usd": 2.5,
            "x_engagement_usd": 0.1,
            "digital_product_sale_multiplier": 1.0,
            "grant_contract_win_multiplier": 0.5,
        },
    },
}

LEGACY_OUTCOME_FIELD_ALIASES: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("github_stars",), "github_star_usd", "github_stars"),
    (("github_forks",), "github_fork_usd", "github_forks"),
    (("x_engagements", "x_engagement"), "x_engagement_usd", "x_engagement"),
    (("digital_product_sales_usd",), "digital_product_sale_multiplier", "digital_product_sales"),
    (("grant_contract_wins_usd",), "grant_contract_win_multiplier", "grant_contract_wins"),
)


def _pos_num(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return 0.0


def normalize_metric_weights(raw: Any) -> dict[str, float]:
    """Normalize any user-defined positive numeric outcome metric weight map."""
    if not isinstance(raw, Mapping):
        return {}
    cleaned: dict[str, float] = {}
    for key, val in raw.items():
        clean_key = str(key).strip()
        if clean_key and isinstance(val, int | float) and not isinstance(val, bool):
            cleaned[clean_key] = max(0.0, float(val))
    return cleaned


def load_harness_outcome_policy(
    harness_id: str, catalogs_dir: Path | None = None
) -> dict[str, Any]:
    """Load declarative ``outcome_calibration_policy`` for ``harness_id`` from harnesses.json."""
    clean_id = harness_id.strip().lower() or "dev"
    default_label = "Work Mode" if clean_id == "prod" else "Eval Lab"
    fallback = {
        "harness_id": clean_id,
        "mode_label": default_label,
        "default_outcome_profile": "off",
        "allow_outcome_profiles": clean_id == "prod",
    }
    root = catalogs_dir or Path("catalogs")
    payload, err = load_catalog_payload(root / "harnesses.json")
    if err is not None or not isinstance(payload, Mapping):
        return fallback
    entries = payload.get("harnesses")
    if not isinstance(entries, list):
        return fallback
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("harness_id") or "").strip().lower() != clean_id:
            continue
        raw_pol = entry.get("outcome_calibration_policy")
        if not isinstance(raw_pol, Mapping):
            return fallback
        return {
            "harness_id": clean_id,
            "mode_label": str(raw_pol.get("mode_label") or default_label).strip(),
            "default_outcome_profile": str(raw_pol.get("default_outcome_profile") or "off").strip(),
            "allow_outcome_profiles": bool(raw_pol.get("allow_outcome_profiles", True)),
        }
    return fallback


def _merged_outcome_profiles(policy: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    profiles = {
        name: {
            "enabled": bool(spec["enabled"]),
            "description": str(spec["description"]),
            "outcome_metric_weights": dict(spec["outcome_metric_weights"]),
        }
        for name, spec in DEFAULT_OUTCOME_PROFILES.items()
    }
    raw_profiles = policy.get("outcome_profiles")
    if isinstance(raw_profiles, Mapping):
        for raw_name, raw_spec in raw_profiles.items():
            name = str(raw_name).strip()
            if not name or not isinstance(raw_spec, Mapping):
                continue
            weights = normalize_metric_weights(
                raw_spec.get("outcome_metric_weights") or raw_spec.get("actual_outcome_weights")
            )
            profiles[name] = {
                "enabled": bool(raw_spec.get("enabled", name.lower() != "off")),
                "description": str(raw_spec.get("description") or name),
                "outcome_metric_weights": weights,
            }
    return profiles


def resolve_active_outcome_profile(
    *,
    outcome_profile: str | None,
    harness_id: str | None,
    policy: Mapping[str, Any],
    has_explicit_outcomes: bool,
    catalogs_dir: Path | None = None,
) -> dict[str, Any]:
    """Resolve active harness mode label, outcome profile name, enabled flag, and weights."""
    explicit_prof = (outcome_profile or "").strip() or None
    explicit_harness = (harness_id or "").strip().lower() or None
    if explicit_harness:
        eff_harness = explicit_harness
    elif explicit_prof and explicit_prof.lower() != "off":
        eff_harness = "prod"
    else:
        eff_harness = "dev"
    harness_pol = load_harness_outcome_policy(eff_harness, catalogs_dir=catalogs_dir)
    mode_label = str(harness_pol["mode_label"])
    profiles = _merged_outcome_profiles(policy)
    top_weights = normalize_metric_weights(
        policy.get("outcome_metric_weights") or policy.get("actual_outcome_weights")
    )
    if (
        explicit_prof is None
        and explicit_harness is None
        and has_explicit_outcomes
        and top_weights
        and not policy.get("outcome_profiles")
    ):
        return {
            "harness_id": "prod",
            "mode_label": "Work Mode",
            "profile_name": "custom",
            "enabled": True,
            "weights": top_weights,
        }
    selected = explicit_prof or str(harness_pol["default_outcome_profile"] or "off").strip()
    allow_profiles = bool(harness_pol.get("allow_outcome_profiles", True))
    if selected.lower() == "off" or not allow_profiles:
        return {
            "harness_id": eff_harness,
            "mode_label": mode_label,
            "profile_name": "off",
            "enabled": False,
            "weights": {},
        }
    if selected not in profiles:
        avail = ", ".join(sorted(profiles))
        raise ValueError(f"unknown outcome_profile {selected!r}; available profiles: {avail}")
    chosen = profiles[selected]
    return {
        "harness_id": eff_harness,
        "mode_label": mode_label,
        "profile_name": selected,
        "enabled": bool(chosen.get("enabled", True)),
        "weights": dict(chosen.get("outcome_metric_weights") or {}),
    }


def _filter_mapping_items(items: Sequence[Any]) -> tuple[list[Mapping[str, Any]], int]:
    valid = [item for item in items if isinstance(item, Mapping)]
    return valid, len(items) - len(valid)


def parse_outcome_text(raw_text: str, *, suffix: str) -> tuple[list[Mapping[str, Any]], int]:
    """Parse delayed outcome records from JSON or JSONL text, counting malformed items."""
    if suffix == ".json":
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            return [], 1
        if isinstance(parsed, list):
            return _filter_mapping_items(parsed)
        if isinstance(parsed, Mapping) and isinstance(parsed.get("outcomes"), list):
            return _filter_mapping_items(parsed["outcomes"])
        return ([parsed], 0) if isinstance(parsed, Mapping) else ([], 1)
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


def _score_legacy_aliases(
    row: Mapping[str, Any], weights: Mapping[str, float]
) -> tuple[float, set[str], set[str]]:
    total = 0.0
    sources: set[str] = set()
    consumed: set[str] = set()
    for aliases, weight_key, source_tag in LEGACY_OUTCOME_FIELD_ALIASES:
        weight = _pos_num(weights.get(weight_key))
        if weight <= 0.0:
            continue
        consumed.add(weight_key)
        consumed.update(aliases)
        qty = next((q for a in aliases if (q := _pos_num(row.get(a))) > 0.0), 0.0)
        if qty > 0.0:
            total += qty * weight
            sources.add(source_tag)
    return total, sources, consumed


def score_outcome_row(
    row: Mapping[str, Any], weights: Mapping[str, float]
) -> tuple[float, set[str]]:
    """Score one outcome row without double-counting alias keys and supporting custom metrics."""
    row_total, sources, consumed = _score_legacy_aliases(row, weights)
    if explicit_src := str(row.get("outcome_type") or row.get("source") or "").strip():
        sources.add(explicit_src)
    nested = row.get("metrics")
    nested_map = nested if isinstance(nested, Mapping) else {}
    for metric_key, raw_weight in weights.items():
        if metric_key in consumed or (weight := _pos_num(raw_weight)) <= 0.0:
            continue
        qty = _pos_num(row.get(metric_key)) or _pos_num(nested_map.get(metric_key))
        if qty > 0.0:
            row_total += qty * weight
            sources.add(metric_key)
    return row_total, sources
