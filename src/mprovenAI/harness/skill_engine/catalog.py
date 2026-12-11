"""Skill catalog paths, entry normalization, and identifier resolution.

``catalogs/skills.json`` stays the single source of truth for inline and file-backed skills.
"""

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

SKILLS_CATALOG_PATH = Path("catalogs/skills.json")
SKILL_ID_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

REQUIRED_SKILL_SECTIONS: tuple[str, ...] = (
    "## Purpose",
    "## Context Projection Requirements",
    "## Exit Condition",
)

REQUIRED_STEP_METADATA: tuple[str, ...] = (
    "Skill ID",
    "Version",
    "Step",
    "Output Schema",
    "Inherited Core Skills",
)


def _is_string_list(value: Any) -> bool:
    """Return True when ``value`` is a list of non-blank strings."""
    return isinstance(value, list) and all(
        isinstance(item, str) and bool(item.strip()) for item in value
    )


def _validate_inline_fields(item: Mapping[str, Any], index: int, skill_id: str) -> str | None:
    """Validate inline contract fields when ``file_path`` is null."""
    if item.get("file_path") is not None:
        return None
    purpose = item.get("purpose")
    exit_condition = item.get("exit_condition")
    reqs = item.get("context_requirements")
    output_contract = item.get("output_contract")
    if not isinstance(purpose, str) or not purpose.strip():
        return f"skills[{index}] ({skill_id}): inline skill requires non-blank purpose"
    if not isinstance(exit_condition, str) or not exit_condition.strip():
        return f"skills[{index}] ({skill_id}): inline skill requires non-blank exit_condition"
    if reqs is not None and (not _is_string_list(reqs) or not reqs):
        return f"skills[{index}] ({skill_id}): context_requirements must be non-empty string list"
    if output_contract is not None and (
        not _is_string_list(output_contract) or not output_contract
    ):
        return f"skills[{index}] ({skill_id}): output_contract must be non-empty string list"
    return None


def _validate_skill_scopes(item: Mapping[str, Any], index: int, skill_id: str) -> str | None:
    """Validate steps, applies_to_harnesses, status, and inline fields on a skill entry."""
    if not _is_string_list(item.get("steps", [])):
        return f"skills[{index}] ({skill_id}): steps must be a list of non-blank strings"
    harnesses = item.get("applies_to_harnesses", ["all"])
    if not _is_string_list(harnesses) or not harnesses:
        return f"skills[{index}] ({skill_id}): applies_to_harnesses must be non-empty string list"
    status = item.get("status", "active")
    if not isinstance(status, str) or status not in {"active", "planned"}:
        return f"skills[{index}] ({skill_id}): status must be active or planned"
    return _validate_inline_fields(item, index, skill_id)


def _validate_skill_fields(item: Mapping[str, Any], index: int) -> str | None:
    """Validate required fields and types on a skill catalog mapping."""
    skill_id = item.get("skill_id")
    if not isinstance(skill_id, str) or not SKILL_ID_PATTERN.fullmatch(skill_id.strip()):
        return f"skills[{index}]: invalid or missing skill_id"
    file_path = item.get("file_path")
    if file_path is not None and (not isinstance(file_path, str) or not file_path.strip()):
        return f"skills[{index}] ({skill_id}): file_path must be non-blank string or null"
    if not isinstance(item.get("is_core"), bool):
        return f"skills[{index}] ({skill_id}): is_core must be boolean"
    return _validate_skill_scopes(item, index, skill_id.strip())


def _clean_optional_str(value: Any) -> str | None:
    """Return a stripped non-empty string or None."""
    return value.strip() if isinstance(value, str) and value.strip() else None


def _clean_str_list(value: Any) -> list[str]:
    """Return a list of stripped strings when ``value`` is a list."""
    return [str(item).strip() for item in value] if isinstance(value, list) else []


def _normalize_skill_entry(item: Any, index: int) -> tuple[dict[str, Any] | None, str | None]:
    """Validate and normalize a single raw catalog entry defensively."""
    if not isinstance(item, dict):
        return None, f"skills[{index}]: expected JSON object"
    error = _validate_skill_fields(item, index)
    if error is not None:
        return None, error
    raw_policy = item.get("check_selection_policy")
    return {
        "skill_id": str(item["skill_id"]).strip(),
        "description": str(item.get("description", "")).strip(),
        "file_path": _clean_optional_str(item.get("file_path")),
        "is_core": bool(item["is_core"]),
        "purpose": str(item.get("purpose", "")).strip(),
        "context_requirements": _clean_str_list(item.get("context_requirements")),
        "output_contract": _clean_str_list(item.get("output_contract")),
        "exit_condition": str(item.get("exit_condition", "")).strip(),
        "output_schema": _clean_optional_str(item.get("output_schema")),
        "applies_to_harnesses": _clean_str_list(item.get("applies_to_harnesses", ["all"])),
        "version": str(item.get("version", "")).strip(),
        "steps": _clean_str_list(item.get("steps")),
        "status": str(item.get("status", "active")),
        "required_tools": _clean_str_list(item.get("required_tools")),
        "delegation_tier": _clean_optional_str(item.get("delegation_tier")),
        "check_selection_policy": dict(raw_policy) if isinstance(raw_policy, Mapping) else None,
    }, None


def load_skills_catalog_with_errors(
    catalog_path: Path = SKILLS_CATALOG_PATH,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Defensively load skill entries and diagnostic errors from ``catalogs/skills.json``."""
    if not catalog_path.is_file():
        return [], [f"skills catalog missing: {catalog_path}"]

    try:
        raw_data = json.loads(catalog_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [], [f"skills catalog unreadable ({catalog_path}): {exc}"]

    if not isinstance(raw_data, dict):
        return [], [f"skills catalog ({catalog_path}): expected JSON object"]

    raw_entries = raw_data.get("skills")
    if not isinstance(raw_entries, list):
        return [], [f"skills catalog ({catalog_path}): missing 'skills' array"]

    entries: list[dict[str, Any]] = []
    errors: list[str] = []
    for index, item in enumerate(raw_entries):
        entry, error = _normalize_skill_entry(item, index)
        if error is not None:
            errors.append(error)
            continue
        if entry is not None:
            entries.append(entry)
    return entries, errors


def load_skills_catalog(catalog_path: Path = SKILLS_CATALOG_PATH) -> list[dict[str, Any]]:
    """Defensively load valid skill catalog entries from ``catalogs/skills.json``."""
    entries, _errors = load_skills_catalog_with_errors(catalog_path)
    return entries


def _applies_to_harness(entry: Mapping[str, Any], harness_id: str | None) -> bool:
    """Return True when ``entry`` applies to ``harness_id`` or when ``harness_id`` is omitted."""
    if harness_id is None:
        return True
    cleaned = harness_id.strip()
    if not cleaned:
        return True
    scopes = entry.get("applies_to_harnesses", ["all"])
    return "all" in scopes or cleaned in scopes


def core_skill_names(catalog_path: Path = SKILLS_CATALOG_PATH) -> tuple[str, ...]:
    """Return sorted active narrow core skill identifiers declared in ``catalogs/skills.json``."""
    entries = load_skills_catalog(catalog_path)
    return tuple(
        sorted(
            entry["skill_id"]
            for entry in entries
            if entry["is_core"] and entry["status"] == "active"
        )
    )


def resolve_step_skills(
    step_name: str,
    catalog_path: Path = SKILLS_CATALOG_PATH,
    *,
    harness_id: str | None = None,
) -> tuple[str, ...]:
    """Return active non-core skill identifiers bound to ``step_name`` and ``harness_id``."""
    normalized = step_name.strip()
    if not normalized:
        return ()
    entries = load_skills_catalog(catalog_path)
    return tuple(
        entry["skill_id"]
        for entry in entries
        if not entry["is_core"]
        and entry["status"] == "active"
        and normalized in entry["steps"]
        and _applies_to_harness(entry, harness_id)
    )


def resolve_skill_entry(
    skill_name: str,
    catalog_path: Path = SKILLS_CATALOG_PATH,
) -> dict[str, Any]:
    """Resolve a validated skill identifier to its entry in ``catalogs/skills.json``."""
    normalized = skill_name.strip()
    if not SKILL_ID_PATTERN.fullmatch(normalized):
        raise ValueError(f"invalid skill identifier: {skill_name!r}")

    for entry in load_skills_catalog(catalog_path):
        if entry["skill_id"] == normalized:
            return entry

    raise FileNotFoundError(f"skill contract missing from catalog: {normalized}")


def resolve_skill_path(
    skill_name: str,
    catalog_path: Path = SKILLS_CATALOG_PATH,
) -> Path:
    """Resolve a file-backed skill identifier to its markdown path via the Skills catalog."""
    entry = resolve_skill_entry(skill_name, catalog_path=catalog_path)
    raw_path = entry.get("file_path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise FileNotFoundError(f"skill contract is inline in catalog without file: {skill_name}")
    skill_path = Path(raw_path)
    if skill_path.is_file():
        return skill_path
    raise FileNotFoundError(f"skill contract missing on disk: {skill_path}")


def find_uncataloged_skill_files(
    catalog_path: Path = SKILLS_CATALOG_PATH,
    base_dir: Path = Path("."),
) -> list[str]:
    """Return markdown files under ``skills/`` absent from ``catalogs/skills.json``."""
    skills_dir = base_dir / "skills"
    if not skills_dir.is_dir():
        return []
    try:
        catalog_path.resolve().relative_to(base_dir.resolve())
    except ValueError:
        return []
    entries = load_skills_catalog(catalog_path)
    cataloged = {
        (base_dir / str(entry["file_path"])).resolve()
        for entry in entries
        if isinstance(entry.get("file_path"), str) and str(entry["file_path"]).strip()
    }
    orphans: list[str] = []
    for md_file in sorted(skills_dir.rglob("*.md")):
        if md_file.resolve() not in cataloged:
            orphans.append(md_file.relative_to(base_dir).as_posix())
    return orphans
