"""Deterministic skill contract loader and validator for the harness.

Resolves narrow core skills and scoped step/governance skills dynamically from
``catalogs/skills.json`` as the single source of truth. Inline catalog contracts
(``file_path: null``) are the primary contract representation (with the legacy
``skills/`` directory retired), while optional file-backed verification helpers
stay available for defensive validation and orphan-file detection.

Focused helpers live under ``mprovenAI.harness.skill_engine`` and stay re-exported here.
"""

from mprovenAI.harness.skill_engine import (
    REQUIRED_SKILL_SECTIONS,
    REQUIRED_STEP_METADATA,
    SKILL_ID_PATTERN,
    SKILLS_CATALOG_PATH,
    core_skill_names,
    extract_section_body,
    find_uncataloged_skill_files,
    load_check_selection_policy,
    load_skill_summary,
    load_skills_catalog,
    load_skills_catalog_with_errors,
    matches_scope_pattern,
    parse_skill_metadata,
    resolve_skill_entry,
    resolve_skill_path,
    resolve_step_skills,
    select_verification_checks,
    validate_check_selection_policy,
    validate_inline_skill_entry,
    validate_skill_contract,
    validate_skill_contract_file,
)

__all__ = [
    "REQUIRED_SKILL_SECTIONS",
    "REQUIRED_STEP_METADATA",
    "SKILL_ID_PATTERN",
    "SKILLS_CATALOG_PATH",
    "core_skill_names",
    "extract_section_body",
    "find_uncataloged_skill_files",
    "load_check_selection_policy",
    "load_skill_summary",
    "load_skills_catalog",
    "load_skills_catalog_with_errors",
    "matches_scope_pattern",
    "parse_skill_metadata",
    "resolve_skill_entry",
    "resolve_skill_path",
    "resolve_step_skills",
    "select_verification_checks",
    "validate_check_selection_policy",
    "validate_inline_skill_entry",
    "validate_skill_contract",
    "validate_skill_contract_file",
]
