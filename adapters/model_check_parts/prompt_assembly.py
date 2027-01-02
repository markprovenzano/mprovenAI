"""Catalog-driven compact prompt blocks for model checks and eval sweeps."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.validate import load_schema

from .namespace import live_model_check
from .skill_injection import (
    format_skill_contract_block,
    load_skill_contracts,
    render_skill_contracts_section,
)

_TEMPLATES_PATH = Path("catalogs/templates.json")
_ROLES_PATH = Path("catalogs/roles.json")
_SKILLS_PATH = Path("catalogs/skills.json")
_AUDIT_SCHEMA = Path("catalogs/schemas/audit_verdict.json")
_FIELD_LIMIT = 180  # safety-invariant: compact prompt envelope field truncation bound
_MAX_SKILLS = 2


def _clip(text: str, limit: int = _FIELD_LIMIT) -> str:
    """Collapse whitespace and bound ``text`` so assembled prompts stay compact."""
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    return f"{clean[: limit - 3].rstrip()}..."


def _as_entries(payload: Mapping[str, Any] | None, key: str) -> list[Mapping[str, Any]]:
    raw = payload.get(key) if isinstance(payload, Mapping) else None
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [item for item in raw if isinstance(item, Mapping)]


def _load(path: Path) -> dict[str, Any] | None:
    loaded, err = load_catalog_payload(path)
    return loaded if err is None and isinstance(loaded, dict) else None


def _active_blocks() -> list[Mapping[str, Any]]:
    return [
        item
        for item in _as_entries(_load(_TEMPLATES_PATH), "templates")
        if item.get("status") == "active" and item.get("template_kind") == "prompt_block"
    ]


def _fill(template: str, values: Mapping[str, str]) -> str:
    rendered = template
    for key, value in values.items():
        rendered = rendered.replace("{" + key + "}", value)
    return "\n".join(line.strip() for line in rendered.splitlines() if line.strip())


def render_prompt_block(block_id: str, values: Mapping[str, str]) -> str:
    """Render one active prompt-assembly block, or an empty string when it is inactive."""
    match = next((item for item in _active_blocks() if str(item.get("id")) == block_id), None)
    if match is None:
        return ""
    path = Path(str(match.get("path") or ""))
    if not path.is_file():
        return ""
    return _fill(path.read_text(encoding="utf-8"), values)


def _join_field(raw: Any) -> str:
    if isinstance(raw, str):
        return _clip(raw)
    if isinstance(raw, Sequence) and not isinstance(raw, str | bytes):
        parts = [str(item).strip() for item in raw if str(item).strip()]
        return _clip("; ".join(parts))
    return ""


def _role_for_workflow(workflow_role: str) -> Mapping[str, Any] | None:
    active = [
        role for role in _as_entries(_load(_ROLES_PATH), "roles") if role.get("status") == "active"
    ]
    if workflow_role == "mismatch_checker":
        return next(
            (role for role in active if role.get("default_output_format_id") == "audit_verdict"),
            None,
        )
    return next(
        (
            role
            for role in active
            if role.get("verbosity_level") == "compact"
            and role.get("delegation_tier") == "routine_local"
        ),
        None,
    )


def _skills_for_role(role: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    wanted = [str(item).strip() for item in role.get("default_skills") or [] if str(item).strip()]
    by_id = {
        str(item.get("skill_id")): item
        for item in _as_entries(_load(_SKILLS_PATH), "skills")
        if item.get("status") == "active"
    }
    return [by_id[skill_id] for skill_id in wanted if skill_id in by_id][:_MAX_SKILLS]


def _csv(items: Any) -> str:
    if not isinstance(items, Sequence) or isinstance(items, str | bytes):
        return ""
    return ", ".join(str(item) for item in items if str(item).strip())


def _audit_schema() -> Mapping[str, Any]:
    try:
        schema = load_schema(_AUDIT_SCHEMA)
    except (OSError, ValueError):
        return {}
    return schema if isinstance(schema, Mapping) else {}


def audit_contract_values(checked_files: str = "") -> dict[str, str]:
    """Return envelope placeholders taken from the strict audit-verdict schema."""
    schema = _audit_schema()
    raw_props = schema.get("properties")
    props: Mapping[str, Any] = raw_props if isinstance(raw_props, Mapping) else {}
    raw_verdict = props.get("verdict")
    verdict = raw_verdict if isinstance(raw_verdict, Mapping) else None
    enum = verdict.get("enum") if isinstance(verdict, Mapping) else ()
    required = schema.get("required")
    required_names = {item.strip() for item in _csv(required).split(",") if item.strip()}
    arrays = [
        name
        for name, prop in props.items()
        if isinstance(prop, Mapping) and prop.get("type") == "array" and name in required_names
    ]
    return {
        "schema_ref": "catalogs/schemas/audit_verdict.json",
        "required_verdict_fields": _csv(required),
        "verdict_enum": _csv(enum),
        "array_fields": _csv(arrays),
        "checked_files": _clip(checked_files) or "the supplied draft",
    }


def render_audit_verdict_contract(checked_files: str = "") -> str:
    """Render the active audit-verdict envelope from the live schema."""
    return render_prompt_block("audit_verdict_envelope_block", audit_contract_values(checked_files))


def drafter_audit_system(prompt_text: str) -> str | None:
    """Return the audit contract when a drafter prompt is graded as an AuditVerdict."""
    if "catalogs/schemas/audit_verdict.json" not in prompt_text:
        return None
    rendered = render_audit_verdict_contract()
    return rendered or None


def align_audit_benchmark_prompt(prompt: str, case: Mapping[str, Any]) -> str:
    """Append the schema-derived audit contract when the rubric grades that schema."""
    rubric = case.get("rubric")
    checks = rubric.get("checks") if isinstance(rubric, Mapping) else None
    if not isinstance(checks, list):
        return prompt
    graded = any(
        isinstance(check, Mapping)
        and str(check.get("schema_ref") or "").endswith("audit_verdict.json")
        for check in checks
    )
    if not graded:
        return prompt
    contract = render_audit_verdict_contract()
    if not contract or contract in prompt:
        return prompt
    return f"{prompt}\n\n{contract}"


def assemble_workflow_preamble(
    workflow_role: str,
    *,
    checked_files: str = "",
    kickoff: Mapping[str, str] | None = None,
) -> str:
    """Build the compact role, skill, and audit-verdict blocks for ``workflow_role``."""
    role = _role_for_workflow(workflow_role)
    parts: list[str] = []
    if role is not None:
        preamble = render_prompt_block(
            "role_preamble_block",
            {
                "role_name": _clip(str(role.get("role_name") or "")),
                "perspective": _clip(str(role.get("perspective") or "")),
                "tone_profile": _clip(str(role.get("tone_profile") or "")),
                "thinking_protocol": _clip(str(role.get("thinking_protocol") or "")),
                "bias_mitigations": _join_field(role.get("bias_mitigations")),
            },
        )
        if preamble:
            parts.append(preamble)
        for skill in _skills_for_role(role):
            contract = render_prompt_block(
                "skill_contract_block",
                {
                    "skill_id": str(skill.get("skill_id") or ""),
                    "purpose": _clip(str(skill.get("purpose") or "")),
                    "context_requirements": _join_field(skill.get("context_requirements")),
                    "output_contract": _join_field(skill.get("output_contract")),
                    "exit_condition": _clip(str(skill.get("exit_condition") or "")),
                },
            )
            if contract:
                parts.append(contract)
    if workflow_role == "mismatch_checker":
        envelope = render_audit_verdict_contract(checked_files)
        if envelope:
            parts.append(envelope)
    if kickoff:
        brief = assemble_session_kickoff({key: _clip(value) for key, value in kickoff.items()})
        if brief:
            parts.append(brief)
    return "\n\n".join(parts)


def assemble_session_kickoff(values: Mapping[str, str]) -> str:
    """Render the active session-kickoff block when the caller supplies live values."""
    return render_prompt_block("session_kickoff_brief_block", values)


def resolve_role_system_text(role: str, system_instruction: str | None) -> str:
    """Resolve explicit system instruction or affirmative default for ``role``."""
    if isinstance(system_instruction, str) and system_instruction.strip():
        return system_instruction.strip()
    instructions = live_model_check("DEFAULT_ROLE_SYSTEM_INSTRUCTIONS")
    base = instructions.get(role, instructions["drafter"])
    preamble = assemble_workflow_preamble(role)
    return f"{preamble}\n\n{base}" if preamble else base


__all__ = [
    "align_audit_benchmark_prompt",
    "assemble_session_kickoff",
    "assemble_workflow_preamble",
    "audit_contract_values",
    "drafter_audit_system",
    "format_skill_contract_block",
    "load_skill_contracts",
    "render_audit_verdict_contract",
    "render_prompt_block",
    "render_skill_contracts_section",
    "resolve_role_system_text",
]
