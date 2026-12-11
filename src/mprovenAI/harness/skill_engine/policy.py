"""Declarative check-selection policy loading and cross-catalog gate validation."""

import json
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.skill_engine.catalog import (
    SKILLS_CATALOG_PATH,
    load_skills_catalog_with_errors,
)


def _load_gate_ids_for_validation(gates_path: Path) -> set[str] | None:
    """Return known gate check_id strings from ``gates_path`` when present on disk."""
    if not gates_path.is_file():
        return None
    try:
        data = json.loads(gates_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    raw_gates = data.get("gates") if isinstance(data, Mapping) else None
    if not isinstance(raw_gates, list):
        return None
    return {
        str(entry["check_id"]).strip()
        for entry in raw_gates
        if isinstance(entry, Mapping)
        and isinstance(entry.get("check_id"), str)
        and entry["check_id"].strip()
    }


def _validate_profile_check_refs(
    profile: Mapping[str, Any],
    profile_id: str,
    profile_ids: set[str],
    known_gate_ids: Collection[str] | None,
) -> list[str]:
    """Validate gate IDs and escalation profile references inside one verification profile."""
    errors: list[str] = []
    if known_gate_ids is not None:
        for cid in profile.get("include_always_check_ids", []):
            if str(cid).strip() not in known_gate_ids:
                errors.append(
                    f"check_selection_policy ({profile_id}): unknown always check_id {cid!r}"
                )
    for rule in profile.get("scope_rules", []):
        if not isinstance(rule, Mapping):
            continue
        escalate = rule.get("escalate_to_profile")
        if isinstance(escalate, str) and escalate.strip() not in profile_ids:
            errors.append(
                f"check_selection_policy ({profile_id}): unknown escalate_to_profile {escalate!r}"
            )
        if known_gate_ids is not None:
            for cid in rule.get("check_ids", []):
                if str(cid).strip() not in known_gate_ids:
                    errors.append(
                        f"check_selection_policy ({profile_id}): unknown rule check_id {cid!r}"
                    )
    return errors


def _index_check_profiles(
    raw_profiles: Sequence[Any],
) -> tuple[dict[str, Mapping[str, Any]], list[str]]:
    """Index verification profiles by unique ``profile_id``."""
    profiles_by_id: dict[str, Mapping[str, Any]] = {}
    errors: list[str] = []
    for index, item in enumerate(raw_profiles):
        if not isinstance(item, Mapping):
            errors.append(f"check_selection_policy: profiles[{index}] expected object")
            continue
        pid = str(item.get("profile_id", "")).strip()
        if not pid:
            errors.append(f"check_selection_policy: profiles[{index}] missing profile_id")
        elif pid in profiles_by_id:
            errors.append(f"check_selection_policy: duplicate profile_id {pid!r}")
        else:
            profiles_by_id[pid] = item
    return profiles_by_id, errors


def validate_check_selection_policy(
    policy: Mapping[str, Any],
    *,
    known_gate_ids: Collection[str] | None = None,
) -> list[str]:
    """Validate declarative ``check_selection_policy`` profiles, defaults, and gate references."""
    raw_profiles = policy.get("profiles")
    if not isinstance(raw_profiles, list) or not raw_profiles:
        return ["check_selection_policy: profiles must be a non-empty list"]

    profiles_by_id, errors = _index_check_profiles(raw_profiles)
    profile_ids = set(profiles_by_id)
    for field_name in ("default_profile_id", "full_profile_id"):
        target = str(policy.get(field_name, "")).strip()
        if not target or target not in profile_ids:
            errors.append(f"check_selection_policy: {field_name} {target!r} absent from profiles")

    harness_map = policy.get("harness_default_profiles", {})
    if isinstance(harness_map, Mapping):
        for h_id, p_id in harness_map.items():
            if str(p_id).strip() not in profile_ids:
                errors.append(
                    f"check_selection_policy: harness_default_profiles[{h_id!r}] "
                    f"unknown profile {p_id!r}"
                )

    for pid, profile in profiles_by_id.items():
        errors.extend(_validate_profile_check_refs(profile, pid, profile_ids, known_gate_ids))
    return errors


def load_check_selection_policy(
    catalog_path: Path = SKILLS_CATALOG_PATH,
    *,
    skill_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None, list[str]]:
    """Load the active declarative ``check_selection_policy`` from ``catalogs/skills.json``."""
    entries, errors = load_skills_catalog_with_errors(catalog_path)
    if errors:
        return None, None, errors
    requested = skill_id.strip() if isinstance(skill_id, str) and skill_id.strip() else None
    for entry in entries:
        if entry.get("status", "active") != "active":
            continue
        if requested is not None and entry["skill_id"] != requested:
            continue
        policy = entry.get("check_selection_policy")
        if isinstance(policy, Mapping):
            return dict(policy), entry["skill_id"], []
    target_label = requested or "any active skill"
    return None, None, [f"check_selection_policy absent on {target_label} in {catalog_path}"]
