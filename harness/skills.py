"""Deterministic skill contract loader and validator for the harness.

Keeps file reads and contract validation inside the harness layer and supplies
explicit skill_loader callables to pure context projection.
"""

import re
from collections.abc import Sequence
from pathlib import Path

from harness.gates import (
    conversation_history_hits,
    negative_framing_detector,
    stateful_drift_detector,
)

SKILLS_DIR = Path("skills")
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

STEP_SKILLS: dict[str, tuple[str, ...]] = {
    "init": ("init-microstep",),
}


def core_skill_names(skills_dir: Path = SKILLS_DIR) -> tuple[str, ...]:
    """Return sorted core skill identifiers found under ``skills_dir / 'core'``."""
    core_dir = skills_dir / "core"
    if not core_dir.exists():
        return ()
    return tuple(sorted(path.stem for path in core_dir.glob("*.md")))


def resolve_step_skills(step_name: str) -> tuple[str, ...]:
    """Return configured step skill identifiers for a microstep name."""
    return STEP_SKILLS.get(step_name, ())


def resolve_skill_path(skill_name: str, skills_dir: Path = SKILLS_DIR) -> Path:
    """Resolve a validated skill identifier to a markdown file under ``skills_dir``."""
    normalized = skill_name.strip()
    if not SKILL_ID_PATTERN.fullmatch(normalized):
        raise ValueError(f"invalid skill identifier: {skill_name!r}")

    step_path = skills_dir / f"{normalized}.md"
    if step_path.is_file():
        return step_path

    core_path = skills_dir / "core" / f"{normalized}.md"
    if core_path.is_file():
        return core_path

    raise FileNotFoundError(f"skill contract missing: {normalized}")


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
    skills_dir: Path = SKILLS_DIR,
) -> list[str]:
    """Read and validate a skill markdown contract file from disk using UTF-8."""
    if not skill_path.is_file():
        return [f"skill file missing: {skill_path}"]

    text = skill_path.read_text(encoding="utf-8")
    expected_core = core_skill_names(skills_dir) if require_step_metadata else ()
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


def load_skill_summary(skill_name: str, skills_dir: Path = SKILLS_DIR) -> str:
    """Validate a disk skill contract and return a compact projection summary."""
    skill_path = resolve_skill_path(skill_name, skills_dir=skills_dir)
    is_step_skill = skill_path.parent == skills_dir
    errors = validate_skill_contract_file(
        skill_path,
        require_step_metadata=is_step_skill,
        skills_dir=skills_dir,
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
