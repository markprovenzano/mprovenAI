"""Affirmative prompts for triage classification, drafting, and repair."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.model_check_parts.skill_injection import render_skill_contracts_section

from .items import IntakeItem

BUCKETS = ("mprovenai_catalog", "mprovenai_roadmap", "external_ideas", "skip")
_ID_MARKER = "## Existing IDs"
_SCHEMA_MARKER = "## Envelope"


def _contract_text(workspace: Path) -> str:
    """Return the ingestion contract text when the file is present."""
    path = workspace / "docs" / "INGESTION_CONTRACT.md"
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8")


def contract_id_excerpt(workspace: Path) -> str:
    """Return every existing catalog ID from the ingestion contract."""
    text = _contract_text(workspace)
    start = text.find(_ID_MARKER)
    body = text[start:] if start >= 0 else text
    return body.strip()


def contract_schema_excerpt(workspace: Path) -> str:
    """Return the envelope, positive-framing rules, and supported-entity fields."""
    text = _contract_text(workspace)
    start = text.find(_SCHEMA_MARKER)
    if start < 0:
        return ""
    end = text.find(_ID_MARKER)
    body = text[start:end] if end > start else text[start:]
    return body.strip()


def _skill_block(
    skill_ids: Sequence[str],
    *,
    skills_catalog: Mapping[str, Any] | None = None,
) -> str:
    """Render compact active skill contracts from ``catalogs/skills/`` when available."""
    rendered = render_skill_contracts_section(
        skill_ids,
        skills_catalog=skills_catalog,
        max_skills=len(skill_ids),
    )
    return f"{rendered}\n" if rendered else ""


def classify_prompt(
    item: IntakeItem,
    id_excerpt: str,
    *,
    skills_catalog: Mapping[str, Any] | None = None,
) -> str:
    """Ask for one four-bucket classification grounded in existing catalog IDs."""
    buckets = ", ".join(BUCKETS)
    return (
        "You are applying the idea-triage-and-scoring skill.\n"
        f"{_skill_block(('idea-triage-and-scoring',), skills_catalog=skills_catalog)}"
        f"Assign exactly one bucket from: {buckets}.\n"
        "Use mprovenai_catalog when the idea is an inbound_core skill, role, tool, or model.\n"
        "Use mprovenai_roadmap when the idea is a future inbound_core mprovenAI slice.\n"
        "Use external_ideas for ARTIFACT INTAKE cards, outbound_artifact, outbound_product, "
        "or ideas belonging outside this repository.\n"
        "Use skip when the idea repeats an existing catalog ID.\n"
        'Reply with one JSON object: {"bucket":"...","rationale":"one sentence"}\n'
        f"Existing IDs:\n{id_excerpt}\n"
        f"Title: {item.title}\n"
        f"Source: {item.source_type}:{item.source_ref}\n"
        f"Text:\n{item.raw_text}\n"
    )


def draft_prompt(
    items: Sequence[IntakeItem],
    id_excerpt: str,
    schema_excerpt: str = "",
    *,
    skills_catalog: Mapping[str, Any] | None = None,
) -> str:
    """Ask the catalog curator for one planned candidate batch."""
    ideas = [
        {"title": item.title, "source_ref": item.source_ref, "text": item.raw_text}
        for item in items
    ]
    rendered = json.dumps(ideas, indent=2)
    return (
        "You are the catalog_curator role using catalog-entry-onboarding.\n"
        f"{_skill_block(('catalog-entry-onboarding',), skills_catalog=skills_catalog)}"
        "Emit one JSON object containing a single planned candidate batch.\n"
        "Include one planned entry for every idea listed below using skills, roles, tools, "
        "or models arrays. Set status to planned on every entry.\n"
        "Set is_core to false and file_path to null on every skill, and include "
        "purpose, exit_condition, and context_requirements as a JSON array of strings.\n"
        "For every tool, include tool_id, category, adapter_type, mcp_server, input_schema, "
        "output_schema, return_truncation_limit, mutability, reversible, requires_confirmation, "
        "timeout_ms, retry_policy, cacheable, rate_limit, status, and description.\n"
        "Use a new identifier that is absent from the existing IDs. "
        "Phrase every description affirmatively.\n"
        f"{_schema_block(schema_excerpt)}"
        f"Existing IDs:\n{id_excerpt}\n"
        f"Ideas:\n{rendered}\n"
    )


def audit_prompt(
    batch: Mapping[str, object],
    *,
    skills_catalog: Mapping[str, Any] | None = None,
) -> str:
    """Ask the structured critic for one compact verdict."""
    rendered = json.dumps(batch, indent=2, sort_keys=True)
    skills = _skill_block(
        ("surface-disagreement", "positive-framing"), skills_catalog=skills_catalog
    )
    return (
        "You are the structured_critic_checker role.\n"
        f"{skills}"
        "Review this planned catalog batch for schema shape, unique IDs, and affirmative wording.\n"
        "Reply with one JSON object: "
        '{"verdict":"approved","plain_english_summary":"one sentence"}\n'
        'Use verdict "changes_requested" when the batch still needs a schema field.\n'
        'Use verdict "blocked" when the batch stays in review for a later pass.\n'
        f"Batch:\n{rendered}\n"
    )


def repair_prompt(
    batch: Mapping[str, object],
    findings: Sequence[str],
    schema_excerpt: str = "",
    *,
    skills_catalog: Mapping[str, Any] | None = None,
) -> str:
    """Ask for one strict JSON repair of a schema-rejected batch."""
    rendered = json.dumps(batch, indent=2, sort_keys=True)
    notes = "\n".join(f"- {item}" for item in findings)
    return (
        "You are applying strict-json-self-repair.\n"
        f"{_skill_block(('strict-json-self-repair',), skills_catalog=skills_catalog)}"
        "Return one corrected planned candidate batch JSON object.\n"
        "Preserve every classified idea across skills, roles, tools, and models while "
        "correcting every finding. Keep status planned, keep skill is_core false, "
        "and include every required field.\n"
        f"{_schema_block(schema_excerpt)}"
        f"Validation findings:\n{notes}\n"
        f"Previous batch:\n{rendered}\n"
    )


def _schema_block(schema_excerpt: str) -> str:
    """Return the contract guidance block when the excerpt is present."""
    if not schema_excerpt.strip():
        return ""
    return f"Ingestion contract:\n{schema_excerpt.strip()}\n"
