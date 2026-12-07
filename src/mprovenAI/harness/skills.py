"""Deterministic skill contract loader and validator for the harness.

Resolves narrow core skills and scoped step/governance skills dynamically from
``catalogs/skills.json`` as the single source of truth. Inline catalog contracts
(``file_path: null``) are the primary contract representation (with the legacy
``skills/`` directory retired), while optional file-backed verification helpers
stay available for defensive validation and orphan-file detection.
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


def _normalize_skill_entry(item: Any, index: int) -> tuple[dict[str, Any] | None, str | None]:
    """Validate and normalize a single raw catalog entry defensively."""
    if not isinstance(item, dict):
        return None, f"skills[{index}]: expected JSON object"
    error = _validate_skill_fields(item, index)
    if error is not None:
        return None, error
    raw_file_path = item.get("file_path")
    normalized_path = raw_file_path.strip() if isinstance(raw_file_path, str) else None
    raw_reqs = item.get("context_requirements", [])
    raw_output_contract = item.get("output_contract", [])
    raw_output_schema = item.get("output_schema")
    output_schema = (
        raw_output_schema.strip()
        if isinstance(raw_output_schema, str) and raw_output_schema.strip()
        else None
    )
    return {
        "skill_id": str(item["skill_id"]).strip(),
        "description": str(item.get("description", "")).strip(),
        "file_path": normalized_path,
        "is_core": bool(item["is_core"]),
        "purpose": str(item.get("purpose", "")).strip(),
        "context_requirements": [str(req).strip() for req in raw_reqs],
        "output_contract": [str(rule).strip() for rule in raw_output_contract],
        "exit_condition": str(item.get("exit_condition", "")).strip(),
        "output_schema": output_schema,
        "applies_to_harnesses": [str(h).strip() for h in item.get("applies_to_harnesses", ["all"])],
        "version": str(item.get("version", "")).strip(),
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


def _check_skill_policy_text(text: str) -> list[str]:
    """Run positive-framing, stateful-drift, and history checks on skill contract text."""
    errors: list[str] = []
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
    errors.extend(_check_skill_policy_text(text))
    return errors


def _validate_inline_output_schema(entry: Mapping[str, Any], base_dir: Path) -> str | None:
    """Verify an inline skill's optional ``output_schema`` file exists on disk."""
    output_schema = entry.get("output_schema")
    if not isinstance(output_schema, str) or not output_schema.strip():
        return None
    schema_path = Path(output_schema.strip())
    resolved = schema_path if schema_path.is_absolute() else (base_dir / schema_path)
    return None if resolved.is_file() else f"output schema missing: {output_schema}"


def validate_inline_skill_entry(
    entry: Mapping[str, Any],
    *,
    base_dir: Path = Path("."),
) -> list[str]:
    """Validate a catalog-inline skill entry (``file_path: null``) for structure and policy."""
    errors: list[str] = []
    purpose = str(entry.get("purpose", "")).strip()
    exit_condition = str(entry.get("exit_condition", "")).strip()
    reqs = entry.get("context_requirements", [])
    output_contract = entry.get("output_contract", [])
    if not purpose:
        errors.append("missing or empty inline purpose")
    if not exit_condition:
        errors.append("missing or empty inline exit_condition")
    if not _is_string_list(reqs) or not reqs:
        errors.append("missing or empty inline context_requirements")
    if output_contract and not _is_string_list(output_contract):
        errors.append("invalid inline output_contract")
    schema_error = _validate_inline_output_schema(entry, base_dir)
    if schema_error is not None:
        errors.append(schema_error)
    text_parts = [str(entry.get("description", "")), purpose, exit_condition]
    if isinstance(reqs, list):
        text_parts.extend(str(r) for r in reqs)
    if isinstance(output_contract, list):
        text_parts.extend(str(rule) for rule in output_contract)
    errors.extend(_check_skill_policy_text(" ".join(text_parts)))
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
    """Validate a cataloged skill contract (inline or file-backed) and return a compact summary."""
    entry = resolve_skill_entry(skill_name, catalog_path=catalog_path)
    raw_path = entry.get("file_path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        errors = validate_inline_skill_entry(entry)
        if errors:
            raise ValueError(f"{skill_name}: {'; '.join(errors)}")
        purpose = str(entry["purpose"]).strip()
        exit_condition = str(entry["exit_condition"]).strip()
        inline_version = str(entry.get("version", "")).strip()
        label = (
            f"{skill_name} (v{inline_version})"
            if not bool(entry.get("is_core")) and inline_version
            else skill_name
        )
        return f"{label}: {purpose} Exit: {exit_condition}"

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
