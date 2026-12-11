"""Path-scope matching, active-gate loading, and verification-profile resolution."""

import fnmatch
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.skill_engine.catalog import (
    _applies_to_harness,
    _clean_optional_str,
    _clean_str_list,
)


def matches_scope_pattern(path_str: str, pattern: str) -> bool:
    """Return True when normalized POSIX ``path_str`` matches glob ``pattern``."""
    norm_path = path_str.strip().replace("\\", "/").lstrip("./")
    norm_pat = pattern.strip().replace("\\", "/").lstrip("./")
    if not norm_path or not norm_pat:
        return False
    if fnmatch.fnmatch(norm_path, norm_pat):
        return True
    if "**/" in norm_pat:
        collapsed = norm_pat.replace("**/", "")
        if fnmatch.fnmatch(norm_path, collapsed):
            return True
    return False


def _load_active_gates_for_harness(
    gates_catalog_path: Path,
    harness_id: str,
) -> tuple[list[dict[str, Any]], set[str], list[str]]:
    """Load active gates applicable to ``harness_id`` and all known gate IDs from catalog."""
    if not gates_catalog_path.is_file():
        return [], set(), [f"gates catalog missing: {gates_catalog_path}"]
    try:
        data = json.loads(gates_catalog_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [], set(), [f"malformed gates catalog ({gates_catalog_path}): {exc}"]
    raw_gates = data.get("gates") if isinstance(data, Mapping) else None
    if not isinstance(raw_gates, list):
        return [], set(), [f"{gates_catalog_path}: missing 'gates' array"]

    active: list[dict[str, Any]] = []
    known: set[str] = set()
    for gate in raw_gates:
        if not isinstance(gate, dict):
            continue
        cid = str(gate.get("check_id", "")).strip()
        if not cid:
            continue
        known.add(cid)
        if gate.get("status", "active") == "active" and _applies_to_harness(gate, harness_id):
            active.append(gate)
    return active, known, []


def _resolve_requested_profile(
    profiles_by_id: Mapping[str, Mapping[str, Any]],
    requested_profile_id: str,
    harness_id: str,
) -> tuple[Mapping[str, Any] | None, str | None]:
    """Resolve an explicitly requested verification profile for ``harness_id``."""
    target = requested_profile_id.strip()
    profile = profiles_by_id.get(target)
    if profile is None:
        return None, f"verification profile {target!r} absent from check_selection_policy"
    if not _applies_to_harness(profile, harness_id):
        return None, f"verification profile {target!r} excludes harness {harness_id!r}"
    return profile, None


def _resolve_starting_profile(
    policy: Mapping[str, Any],
    profiles_by_id: Mapping[str, Mapping[str, Any]],
    *,
    harness_id: str,
    requested_profile_id: str | None,
) -> tuple[Mapping[str, Any] | None, str | None]:
    """Resolve starting verification profile from request, harness default, or policy default."""
    if requested_profile_id is not None and requested_profile_id.strip():
        return _resolve_requested_profile(profiles_by_id, requested_profile_id, harness_id)

    harness_defaults = policy.get("harness_default_profiles", {})
    default_id = (
        str(harness_defaults[harness_id]).strip()
        if isinstance(harness_defaults, Mapping) and harness_id in harness_defaults
        else str(policy.get("default_profile_id", "")).strip()
    )
    profile = profiles_by_id.get(default_id)
    if profile is None:
        return None, f"default verification profile {default_id!r} absent from policy"
    if _applies_to_harness(profile, harness_id):
        return profile, None
    full_profile = profiles_by_id.get(str(policy.get("full_profile_id", "")).strip())
    if full_profile is not None and _applies_to_harness(full_profile, harness_id):
        return full_profile, None
    return None, f"no eligible verification profile for harness {harness_id!r}"


def _append_unique(items: list[str], candidate: str | None) -> None:
    """Append a non-empty string to ``items`` if not already present."""
    if candidate and candidate not in items:
        items.append(candidate)


def _match_rule_for_file(  # noqa: PLR0913
    path_str: str,
    rule: Mapping[str, Any],
    selected_checks: set[str],
    matched_rules: list[str],
    test_patterns: list[str],
    rule_escalations: list[str],
) -> bool:
    """Apply one scope rule to ``path_str`` and return True when matched."""
    patterns = [str(p) for p in rule.get("path_patterns", []) if isinstance(p, str)]
    if not any(matches_scope_pattern(path_str, pat) for pat in patterns):
        return False
    _append_unique(matched_rules, _clean_optional_str(rule.get("rule_id")))
    selected_checks.update(cid for cid in _clean_str_list(rule.get("check_ids")) if cid)
    for tpat in _clean_str_list(rule.get("test_patterns")):
        _append_unique(test_patterns, tpat)
    _append_unique(rule_escalations, _clean_optional_str(rule.get("escalate_to_profile")))
    return True


def _evaluate_scope_rules(
    normalized_files: Sequence[str],
    profile: Mapping[str, Any],
) -> tuple[set[str], list[str], list[str], list[str], list[str]]:
    """Match ``normalized_files`` against ``profile`` scope rules and collect check/test plans."""
    selected_checks: set[str] = {
        cid for cid in _clean_str_list(profile.get("include_always_check_ids")) if cid
    }
    matched_rules: list[str] = []
    test_patterns: list[str] = []
    rule_escalations: list[str] = []
    unmatched_files: list[str] = []

    rules = [r for r in profile.get("scope_rules", []) if isinstance(r, Mapping)]
    for path_str in normalized_files:
        matched = False
        for rule in rules:
            if _match_rule_for_file(
                path_str, rule, selected_checks, matched_rules, test_patterns, rule_escalations
            ):
                matched = True
        if not matched:
            unmatched_files.append(path_str)
    return selected_checks, matched_rules, test_patterns, rule_escalations, unmatched_files


def _check_full_escalation_triggers(
    normalized_files: Sequence[str],
    policy: Mapping[str, Any],
    *,
    force_full: bool,
) -> list[str]:
    """Return escalation reasons triggering full verification from declarative policy rules."""
    reasons: list[str] = []
    if force_full:
        reasons.append("explicit_force_full")
    threshold = int(policy.get("escalation_change_count_threshold", 12))
    if len(normalized_files) >= threshold:
        reasons.append(f"change_count_threshold ({len(normalized_files)} >= {threshold})")
    esc_patterns = [
        str(p) for p in policy.get("full_escalation_patterns", []) if isinstance(p, str)
    ]
    for path_str in normalized_files:
        if any(matches_scope_pattern(path_str, pat) for pat in esc_patterns):
            reasons.append(f"high_impact_path ({path_str})")
    return reasons
