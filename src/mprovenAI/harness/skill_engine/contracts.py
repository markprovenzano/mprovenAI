"""Markdown and inline skill-contract validation plus compact skill summaries."""

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.gates import (
    conversation_history_hits,
    negative_framing_detector,
    stateful_drift_detector,
)
from mprovenAI.harness.skill_engine.catalog import (
    REQUIRED_SKILL_SECTIONS,
    REQUIRED_STEP_METADATA,
    SKILL_ID_PATTERN,
    SKILLS_CATALOG_PATH,
    _clean_str_list,
    _is_string_list,
    core_skill_names,
    resolve_skill_entry,
    resolve_skill_path,
)
from mprovenAI.harness.skill_engine.policy import (
    _load_gate_ids_for_validation,
    validate_check_selection_policy,
)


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


def _collect_inline_text_parts(
    entry: Mapping[str, Any],
    purpose: str,
    exit_condition: str,
) -> list[str]:
    """Flatten string fields of an inline skill entry for policy scanning."""
    parts = [str(entry.get("description", "")), purpose, exit_condition]
    parts.extend(_clean_str_list(entry.get("context_requirements")))
    parts.extend(_clean_str_list(entry.get("output_contract")))
    return parts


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
    policy = entry.get("check_selection_policy")
    if isinstance(policy, Mapping):
        known_gates = _load_gate_ids_for_validation(base_dir / "catalogs" / "gates.json")
        errors.extend(validate_check_selection_policy(policy, known_gate_ids=known_gates))
    errors.extend(
        _check_skill_policy_text(
            " ".join(_collect_inline_text_parts(entry, purpose, exit_condition))
        )
    )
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
