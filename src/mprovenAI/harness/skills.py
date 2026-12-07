"""Deterministic skill contract loader and validator for the harness.

Resolves narrow core skills and scoped step/governance skills dynamically from
``catalogs/skills.json`` as the single source of truth. Inline catalog contracts
(``file_path: null``) are the primary contract representation (with the legacy
``skills/`` directory retired), while optional file-backed verification helpers
stay available for defensive validation and orphan-file detection.
"""

import fnmatch
import json
import re
from collections.abc import Collection, Mapping, Sequence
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
