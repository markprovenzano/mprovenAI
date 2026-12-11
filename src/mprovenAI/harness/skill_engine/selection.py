"""Deterministic verification-plan assembly from catalog scope and escalation rules."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.skill_engine.catalog import SKILLS_CATALOG_PATH
from mprovenAI.harness.skill_engine.policy import (
    load_check_selection_policy,
    validate_check_selection_policy,
)
from mprovenAI.harness.skill_engine.scope import (
    _check_full_escalation_triggers,
    _evaluate_scope_rules,
    _load_active_gates_for_harness,
    _resolve_starting_profile,
)


def _blocked_check_plan(harness_id: str, errors: Sequence[str]) -> dict[str, Any]:
    """Build a fail-closed blocked check-selection plan."""
    return {
        "status": "blocked",
        "skill_id": None,
        "harness_id": harness_id,
        "selected_profile_id": None,
        "verification_tier": None,
        "escalated_to_full": False,
        "escalation_reasons": [],
        "matched_rule_ids": [],
        "selected_check_ids": [],
        "skipped_check_ids": [],
        "recommended_pre_commit_hooks": [],
        "recommended_test_scope": "none",
        "recommended_test_patterns": [],
        "estimated_token_budget": 0,
        "full_token_budget": 0,
        "estimated_tokens_saved": 0,
        "errors": list(errors),
    }


def _finalize_check_plan(  # noqa: PLR0913
    *,
    skill_id: str,
    harness_id: str,
    active_profile: Mapping[str, Any],
    full_profile: Mapping[str, Any],
    active_gate_ids: Sequence[str],
    selected_set: set[str],
    matched_rules: list[str],
    test_patterns: list[str],
    escalation_reasons: list[str],
    escalated_to_full: bool,
) -> dict[str, Any]:
    """Assemble the final deterministic verification plan with token-conservation metrics."""
    include_all = bool(active_profile.get("include_all_active_gates", False))
    ordered_selected = (
        list(active_gate_ids)
        if include_all
        else [cid for cid in active_gate_ids if cid in selected_set]
    )
    selected_lookup = set(ordered_selected)
    skipped = [cid for cid in active_gate_ids if cid not in selected_lookup]
    est_budget = int(active_profile.get("max_token_budget", 0))
    full_budget = int(full_profile.get("max_token_budget", est_budget))
    return {
        "status": "selected",
        "skill_id": skill_id,
        "harness_id": harness_id,
        "selected_profile_id": str(active_profile["profile_id"]),
        "verification_tier": str(active_profile.get("verification_tier", "minimal")),
        "escalated_to_full": escalated_to_full,
        "escalation_reasons": escalation_reasons,
        "matched_rule_ids": matched_rules,
        "selected_check_ids": ordered_selected,
        "skipped_check_ids": skipped,
        "recommended_pre_commit_hooks": list(active_profile.get("include_pre_commit_hooks", [])),
        "recommended_test_scope": str(active_profile.get("include_test_scope", "none")),
        "recommended_test_patterns": test_patterns,
        "estimated_token_budget": est_budget,
        "full_token_budget": full_budget,
        "estimated_tokens_saved": max(0, full_budget - est_budget),
        "errors": [],
    }


def _apply_scope_and_escalation(
    normalized_files: Sequence[str],
    active_profile: Mapping[str, Any],
    profiles_by_id: Mapping[str, Mapping[str, Any]],
    policy: Mapping[str, Any],
    *,
    force_full: bool,
) -> tuple[Mapping[str, Any], set[str], list[str], list[str], list[str], bool]:
    """Evaluate scope rules and declarative escalation rules against ``normalized_files``."""
    full_id = str(policy["full_profile_id"]).strip()
    full_profile = profiles_by_id[full_id]
    full_reasons = _check_full_escalation_triggers(normalized_files, policy, force_full=force_full)

    selected_set, matched_rules, test_patterns, rule_escs, unmatched = _evaluate_scope_rules(
        normalized_files,
        active_profile,
    )
    if not bool(active_profile.get("include_all_active_gates", False)):
        if rule_escs and rule_escs[0] in profiles_by_id:
            target_id = rule_escs[0]
            if target_id == full_id:
                full_reasons.append(f"scope_rule_escalation ({target_id})")
            elif not full_reasons and not unmatched:
                active_profile = profiles_by_id[target_id]
                selected_set, matched_rules, test_patterns, _, unmatched = _evaluate_scope_rules(
                    normalized_files,
                    active_profile,
                )
        if unmatched:
            full_reasons.extend(f"unclassified_path ({path_str})" for path_str in unmatched)

    escalated_to_full = bool(full_reasons) and str(active_profile["profile_id"]) != full_id
    if escalated_to_full:
        active_profile = full_profile
        selected_set, matched_rules, test_patterns, _, _ = _evaluate_scope_rules(
            normalized_files,
            active_profile,
        )
    return (
        active_profile,
        selected_set,
        matched_rules,
        test_patterns,
        full_reasons,
        escalated_to_full,
    )


def select_verification_checks(  # noqa: PLR0913
    changed_files: Sequence[str],
    *,
    harness_id: str = "dev",
    requested_profile_id: str | None = None,
    force_full: bool = False,
    skill_id: str | None = None,
    skills_catalog_path: Path = SKILLS_CATALOG_PATH,
    gates_catalog_path: Path = Path("catalogs/gates.json"),
) -> dict[str, Any]:
    """Select minimal, targeted, or full verification checks purely from JSON catalogs."""
    cleaned_harness = harness_id.strip() or "dev"
    policy, resolved_skill_id, load_errors = load_check_selection_policy(
        skills_catalog_path,
        skill_id=skill_id,
    )
    if load_errors or policy is None or resolved_skill_id is None:
        return _blocked_check_plan(cleaned_harness, load_errors or ["missing policy"])

    active_gates, known_gate_ids, gate_errors = _load_active_gates_for_harness(
        gates_catalog_path,
        cleaned_harness,
    )
    policy_errors = gate_errors + validate_check_selection_policy(
        policy,
        known_gate_ids=known_gate_ids if not gate_errors else None,
    )
    if policy_errors:
        return _blocked_check_plan(cleaned_harness, policy_errors)

    profiles_by_id = {str(p["profile_id"]).strip(): p for p in policy["profiles"]}
    active_profile, prof_err = _resolve_starting_profile(
        policy,
        profiles_by_id,
        harness_id=cleaned_harness,
        requested_profile_id=requested_profile_id,
    )
    if prof_err is not None or active_profile is None:
        return _blocked_check_plan(cleaned_harness, [prof_err or "profile unavailable"])

    normalized_files = sorted(
        {
            str(p).strip().replace("\\", "/").lstrip("./")
            for p in changed_files
            if isinstance(p, str) and p.strip()
        }
    )
    (
        final_profile,
        selected_set,
        matched_rules,
        test_patterns,
        reasons,
        escalated_to_full,
    ) = _apply_scope_and_escalation(
        normalized_files,
        active_profile,
        profiles_by_id,
        policy,
        force_full=force_full,
    )
    full_profile = profiles_by_id[str(policy["full_profile_id"]).strip()]
    active_gate_ids = [str(g["check_id"]).strip() for g in active_gates]
    return _finalize_check_plan(
        skill_id=resolved_skill_id,
        harness_id=cleaned_harness,
        active_profile=final_profile,
        full_profile=full_profile,
        active_gate_ids=active_gate_ids,
        selected_set=selected_set,
        matched_rules=matched_rules,
        test_patterns=test_patterns,
        escalation_reasons=reasons,
        escalated_to_full=escalated_to_full,
    )
