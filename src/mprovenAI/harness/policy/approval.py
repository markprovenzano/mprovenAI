"""Declarative approval policy evaluation from catalog profile fields."""

from collections.abc import Mapping, Sequence
from typing import Any

from mprovenAI.harness.policy.constants import VALID_APPROVAL_MODES


def _extract_approval_config(profile: Mapping[str, Any]) -> tuple[str, set[str], str | None]:
    """Extract normalized (mode, trigger_conditions, approver_role) from catalog profile data."""
    policy = profile.get("approval_policy")
    if isinstance(policy, Mapping):
        mode = str(policy.get("mode", "always")).strip().lower()
        raw_triggers = policy.get("trigger_conditions", [])
        triggers = (
            {str(item).strip() for item in raw_triggers if isinstance(item, str) and item.strip()}
            if isinstance(raw_triggers, list)
            else set()
        )
        raw_role = policy.get("approver_role")
        role = raw_role.strip() if isinstance(raw_role, str) and raw_role.strip() else None
        return mode, triggers, role

    stop_conditions = profile.get("stop_conditions", [])
    has_stop_gate = isinstance(stop_conditions, list) and (
        "human_approval_required" in stop_conditions
    )
    if profile.get("human_approval_gate") is True and has_stop_gate:
        return "always", {"state_commit", "high_stakes"}, None
    if profile.get("human_approval_gate") is True:
        return "on_high_stakes", {"high_stakes"}, None
    return "none", set(), None


def _collect_approval_triggers(
    goal: Mapping[str, Any] | None,
    complexity: str,
    runtime_triggers: Sequence[str],
) -> set[str]:
    """Collect active trigger tokens from runtime events, goal mutation_triggers, and complexity."""
    triggers = {item.strip() for item in runtime_triggers if isinstance(item, str) and item.strip()}
    if isinstance(goal, Mapping):
        raw_mutation = goal.get("mutation_triggers")
        if isinstance(raw_mutation, list):
            triggers.update(
                item.strip() for item in raw_mutation if isinstance(item, str) and item.strip()
            )
    if complexity == "high_stakes":
        triggers.add("high_stakes")
    return triggers


def _evaluate_approval_mode(
    mode: str,
    *,
    complexity: str,
    explicit_request: bool,
    matched: Sequence[str],
) -> tuple[bool, str]:
    """Evaluate required boolean and reason string for a normalized approval_policy mode."""
    result: tuple[bool, str]
    if mode not in VALID_APPROVAL_MODES:
        result = (True, f"fail-closed on unrecognized approval_policy mode: {mode}")
    elif mode == "always":
        result = (True, "approval_policy mode always requires human approval")
    elif mode == "on_high_stakes":
        required = complexity == "high_stakes" or explicit_request or bool(matched)
        result = (
            required,
            "approval_policy mode on_high_stakes matched" if required else "deferred",
        )
    elif mode == "on_mutation":
        if matched:
            result = (True, f"approval_policy mode on_mutation matched triggers {list(matched)}")
        elif explicit_request:
            result = (True, "explicit require_human_approval requested")
        else:
            result = (False, "approval_policy mode on_mutation inactive")
    elif explicit_request:
        result = (True, "explicit require_human_approval requested")
    else:
        result = (False, "approval_policy mode none")
    return result


def evaluate_approval_policy(
    profile: Mapping[str, Any],
    goal: Mapping[str, Any] | None = None,
    *,
    runtime_triggers: Sequence[str] = (),
) -> dict[str, Any]:
    """Declaratively evaluate approval_policy from catalog fields without harness-name branches."""
    mode, trigger_conditions, approver_role = _extract_approval_config(profile)
    complexity = (
        str(goal.get("complexity", "standard")).strip().lower()
        if isinstance(goal, Mapping)
        else "standard"
    )
    explicit_request = isinstance(goal, Mapping) and goal.get("require_human_approval") is True
    candidate_triggers = _collect_approval_triggers(goal, complexity, runtime_triggers)
    matched = sorted(candidate_triggers & trigger_conditions)
    required, reason = _evaluate_approval_mode(
        mode,
        complexity=complexity,
        explicit_request=explicit_request,
        matched=matched,
    )
    return {
        "required": required,
        "mode": mode,
        "approver_role": approver_role,
        "matched_triggers": matched,
        "reason": reason,
    }
