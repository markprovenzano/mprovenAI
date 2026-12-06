"""Deterministic skill contract loader and validator for the harness.

Resolves core and step skills dynamically from ``catalogs/skills.json`` without
hardcoded directory traversal, keeping file reads and validation inside the
harness layer and supplying explicit ``skill_loader`` callables to pure
context projection.
"""

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.gates import (
    conversation_history_hits,
    negative_framing_detector,
    stateful_drift_detector,
)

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


def _validate_skill_fields(item: Mapping[str, Any], index: int) -> str | None:
    """Validate required fields and types on a skill catalog mapping."""
    skill_id = item.get("skill_id")
    if not isinstance(skill_id, str) or not SKILL_ID_PATTERN.fullmatch(skill_id.strip()):
        return f"skills[{index}]: invalid or missing skill_id"
    file_path = item.get("file_path")
    if not isinstance(file_path, str) or not file_path.strip():
        return f"skills[{index}] ({skill_id}): missing file_path"
    if not isinstance(item.get("is_core"), bool):
        return f"skills[{index}] ({skill_id}): is_core must be boolean"
    raw_steps = item.get("steps", [])
    if not isinstance(raw_steps, list) or any(
        not isinstance(step, str) or not step.strip() for step in raw_steps
    ):
        return f"skills[{index}] ({skill_id}): steps must be a list of non-blank strings"
    status = item.get("status", "active")
    if not isinstance(status, str) or status not in {"active", "planned"}:
        return f"skills[{index}] ({skill_id}): status must be active or planned"
    return None


def _normalize_skill_entry(item: Any, index: int) -> tuple[dict[str, Any] | None, str | None]:
    """Validate and normalize a single raw catalog entry defensively."""
    if not isinstance(item, dict):
        return None, f"skills[{index}]: expected JSON object"
    error = _validate_skill_fields(item, index)
    if error is not None:
        return None, error
    return {
        "skill_id": str(item["skill_id"]).strip(),
        "description": str(item.get("description", "")).strip(),
        "file_path": str(item["file_path"]).strip(),
        "is_core": bool(item["is_core"]),
        "steps": [str(step).strip() for step in item.get("steps", [])],
        "status": str(item.get("status", "active")),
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


def core_skill_names(catalog_path: Path = SKILLS_CATALOG_PATH) -> tuple[str, ...]:
    """Return sorted active core skill identifiers declared in ``catalogs/skills.json``."""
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
) -> tuple[str, ...]:
    """Return cataloged active step skill identifiers bound to a microstep name."""
    normalized = step_name.strip()
    if not normalized:
        return ()
    entries = load_skills_catalog(catalog_path)
    return tuple(
        entry["skill_id"]
        for entry in entries
        if not entry["is_core"] and entry["status"] == "active" and normalized in entry["steps"]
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
    """Resolve a validated skill identifier to its markdown contract path via the Skills catalog."""
    entry = resolve_skill_entry(skill_name, catalog_path=catalog_path)
    skill_path = Path(entry["file_path"])
    if skill_path.is_file():
        return skill_path
    raise FileNotFoundError(f"skill contract missing on disk: {skill_path}")


def parse_skill_metadata(text: str) -> dict[str, str]:
    """Extract bullet metadata pairs (``- Key: value``) from a skill contract."""
    metadata: dict[str, str] = {}
    for line in text.splitlines():
        if line.startswith("## "):
            break
        match = re.match(r"^- ([A-Za-z][A-Za-z0-9 ]+):\s*(.+?)\s*$", line)
        if match:
            key = match.group(1).strip()
            value = match.group(2).strip().strip("`")
            metadata[key] = value
    return metadata


def extract_section_body(text: str, heading: str) -> str:
    """Return the trimmed body text beneath a level-2 markdown heading."""
    lines = text.splitlines()
    collecting = False
    collected: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped == heading:
            collecting = True
            continue
        if collecting and stripped.startswith("## "):
            break
        if collecting and stripped:
            collected.append(stripped)
    return " ".join(collected)


def _validate_sections(text: str) -> list[str]:
    """Verify heading and required non-empty contract sections."""
    errors: list[str] = []
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or not lines[0].startswith("# "):
        errors.append("missing top-level markdown title")
    for heading in REQUIRED_SKILL_SECTIONS:
        if not extract_section_body(text, heading):
            errors.append(f"missing or empty section: {heading}")
    return errors


def _validate_step_metadata(
    text: str,
    expected_core_skills: Sequence[str],
) -> list[str]:
    """Verify required metadata fields and inherited core skills for step skills."""
    errors: list[str] = []
    metadata = parse_skill_metadata(text)
    for field in REQUIRED_STEP_METADATA:
        if not metadata.get(field, "").strip():
            errors.append(f"missing step skill metadata: {field}")

    skill_id = metadata.get("Skill ID", "")
    if skill_id and not SKILL_ID_PATTERN.fullmatch(skill_id):
        errors.append(f"invalid Skill ID metadata: {skill_id!r}")

    inherited_raw = metadata.get("Inherited Core Skills", "")
    inherited = {item.strip().strip("`") for item in inherited_raw.split(",") if item.strip()}
    for core_name in expected_core_skills:
        if core_name not in inherited:
            errors.append(f"missing inherited core skill: {core_name}")

    return errors


def validate_skill_contract(
    text: str,
    *,
    require_step_metadata: bool = False,
    expected_core_skills: Sequence[str] = (),
) -> list[str]:
    """Validate skill markdown contract structure, metadata, framing, drift, and history."""
    errors = _validate_sections(text)
    if require_step_metadata:
        errors.extend(_validate_step_metadata(text, expected_core_skills))

    framing_hits = negative_framing_detector(text)
    if framing_hits:
        errors.append(f"negative framing in skill: {framing_hits}")

    drift_hits = stateful_drift_detector(text)
    if drift_hits:
        errors.append(f"stateful drift in skill: {drift_hits}")

    history_hits = conversation_history_hits(text)
    if history_hits:
        errors.append(f"conversation history in skill: {history_hits}")

    return errors


def validate_skill_contract_file(
    skill_path: Path,
    *,
    require_step_metadata: bool = False,
    catalog_path: Path = SKILLS_CATALOG_PATH,
) -> list[str]:
    """Read and validate a skill markdown contract file from disk using UTF-8."""
    if not skill_path.is_file():
        return [f"skill file missing: {skill_path}"]

    text = skill_path.read_text(encoding="utf-8")
    expected_core = core_skill_names(catalog_path) if require_step_metadata else ()
    errors = validate_skill_contract(
        text,
        require_step_metadata=require_step_metadata,
        expected_core_skills=expected_core,
    )
    if require_step_metadata:
        metadata = parse_skill_metadata(text)
        output_schema = metadata.get("Output Schema", "")
        if output_schema and not Path(output_schema).is_file():
            errors.append(f"output schema missing: {output_schema}")
    return errors


def load_skill_summary(
    skill_name: str,
    catalog_path: Path = SKILLS_CATALOG_PATH,
) -> str:
    """Validate a cataloged skill contract and return a compact projection summary."""
    entry = resolve_skill_entry(skill_name, catalog_path=catalog_path)
    skill_path = resolve_skill_path(skill_name, catalog_path=catalog_path)
    is_step_skill = not bool(entry["is_core"])
    errors = validate_skill_contract_file(
        skill_path,
        require_step_metadata=is_step_skill,
        catalog_path=catalog_path,
    )
    if errors:
        joined = "; ".join(errors)
        raise ValueError(f"{skill_name}: {joined}")

    text = skill_path.read_text(encoding="utf-8")
    metadata = parse_skill_metadata(text)
    purpose = extract_section_body(text, "## Purpose")
    exit_condition = extract_section_body(text, "## Exit Condition")
    version = metadata.get("Version")
    label = f"{skill_name} (v{version})" if version else skill_name
    return f"{label}: {purpose} Exit: {exit_condition}"
