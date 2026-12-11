"""Harness catalog loading and active profile resolution."""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mprovenAI.harness.loop.context import HARNESSES_CATALOG_PATH
from mprovenAI.harness.runtime_policy import evaluate_approval_policy


def _is_positive_int(value: Any) -> bool:
    """Return True when value is a positive integer excluding booleans."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _validate_harness_topology_fields(
    entry: Mapping[str, Any],
    harness_id: str,
    index: int,
    path: Path,
) -> str | None:
    """Confirm a harness entry omits retired inline stages and holds valid topology ID."""
    if "execution_stages" in entry:
        return (
            f"{path}: harnesses[{index}] ({harness_id}) defines retired inline "
            "execution_stages; specify default_loop_topology_id"
        )
    raw_topology_id = entry.get("default_loop_topology_id")
    if raw_topology_id is not None and (
        not isinstance(raw_topology_id, str) or not raw_topology_id.strip()
    ):
        return f"{path}: harnesses[{index}] ({harness_id}) invalid default_loop_topology_id"
    return None


def _validate_harness_bounds(
    entry: Mapping[str, Any],
    harness_id: str,
    index: int,
    path: Path,
) -> str | None:
    """Validate numeric loop limits, approval flag, stop_conditions, and mount fields."""
    for int_field in ("max_iterations", "loop_detection_threshold", "max_wall_clock_seconds"):
        if not _is_positive_int(entry.get(int_field)):
            return f"{path}: harnesses[{index}] ({harness_id}) invalid {int_field}"

    if not isinstance(entry.get("human_approval_gate"), bool):
        return f"{path}: harnesses[{index}] ({harness_id}) human_approval_gate must be boolean"

    stop_conditions = entry.get("stop_conditions")
    if not isinstance(stop_conditions, list) or any(
        not isinstance(item, str) or not item.strip() for item in stop_conditions
    ):
        return f"{path}: harnesses[{index}] ({harness_id}) invalid stop_conditions"

    mount = entry.get("filesystem_mount")
    if not isinstance(mount, str) or not mount.strip():
        return f"{path}: harnesses[{index}] ({harness_id}) missing valid filesystem_mount"

    return _validate_harness_topology_fields(entry, harness_id, index, path)


def _validate_harness_entry(entry: Any, index: int, path: Path) -> str | None:
    """Validate required fields and numeric bounds on one harness catalog entry."""
    if not isinstance(entry, dict):
        return f"{path}: harnesses[{index}] expected JSON object"

    harness_id = entry.get("harness_id")
    if not isinstance(harness_id, str) or not harness_id.strip():
        return f"{path}: harnesses[{index}] missing valid harness_id"

    harness_type = entry.get("harness_type")
    if not isinstance(harness_type, str) or not harness_type.strip():
        return f"{path}: harnesses[{index}] ({harness_id}) missing valid harness_type"

    return _validate_harness_bounds(entry, harness_id, index, path)


def load_harnesses_catalog(
    path: Path = HARNESSES_CATALOG_PATH,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Defensively load harness profiles and diagnostic errors from ``catalogs/harnesses.json``."""
    if not path.is_file():
        return [], [f"harnesses catalog missing: {path}"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [], [f"malformed or unreadable harnesses catalog ({path}): {exc}"]

    if not isinstance(data, dict):
        return [], [f"expected JSON object at root ({path})"]

    raw_harnesses = data.get("harnesses")
    if not isinstance(raw_harnesses, list):
        return [], [f"{path}: missing or invalid 'harnesses' array"]

    profiles: list[dict[str, Any]] = []
    errors: list[str] = []
    for index, entry in enumerate(raw_harnesses):
        error = _validate_harness_entry(entry, index, path)
        if error is not None:
            errors.append(error)
            continue
        profiles.append(entry)
    return profiles, errors


def resolve_harness_profile(
    harness_id: str | None = None,
    *,
    catalog_path: Path = HARNESSES_CATALOG_PATH,
) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve one validated harness profile by ID or select the active default profile."""
    profiles, errors = load_harnesses_catalog(catalog_path)
    if errors:
        return None, "; ".join(errors)

    if harness_id is not None:
        if not isinstance(harness_id, str) or not harness_id.strip():
            return None, "invalid harness_id: expected non-blank string"
        cleaned = harness_id.strip()
        for profile in profiles:
            if profile["harness_id"] == cleaned:
                return profile, None
        return None, f"harness profile missing from catalog: {cleaned}"

    active = [profile for profile in profiles if profile.get("status") == "active"]
    if not active:
        return None, f"zero active harness profiles in catalog: {catalog_path}"
    return active[0], None


def _derive_default_stages(profile: Mapping[str, Any]) -> list[str]:
    """Derive a dynamic stage sequence declaratively when execution_stages is omitted."""
    stages = [
        "load_state",
        "project_context",
        "pre_call_gates",
        "invoke_handler",
        "post_call_gates",
    ]
    approval = evaluate_approval_policy(profile)
    if approval["required"]:
        stages.append("human_approval_gate")
    if profile.get("filesystem_mount") != "read_only" and profile.get("harness_type") != "review":
        stages.append("commit_state")
    return stages
