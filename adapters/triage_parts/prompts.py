"""Affirmative prompts for triage classification, drafting, and repair."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path

from .items import IntakeItem

BUCKETS = ("mprovenai_catalog", "mprovenai_roadmap", "external_ideas", "skip")


def contract_id_excerpt(workspace: Path, max_lines: int = 80) -> str:
    """Return the existing-ID section of the ingestion contract, bounded by line count."""
    path = workspace / "docs" / "INGESTION_CONTRACT.md"
    if not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8")
    marker = "## Existing IDs"
    start = text.find(marker)
    body = text[start:] if start >= 0 else text
    return "\n".join(body.splitlines()[:max_lines])


def classify_prompt(item: IntakeItem, id_excerpt: str) -> str:
    """Ask for one four-bucket classification grounded in existing catalog IDs."""
    buckets = ", ".join(BUCKETS)
    return (
        "You are applying the idea-triage-and-scoring skill.\n"
        f"Assign exactly one bucket from: {buckets}.\n"
        "Use mprovenai_catalog when the idea becomes one planned skill, role, tool, or model.\n"
        "Use mprovenai_roadmap when the idea is a future mprovenAI slice.\n"
        "Use external_ideas when the idea belongs outside this repository.\n"
        "Use skip when the idea repeats an existing catalog ID.\n"
        'Reply with one JSON object: {"bucket":"...","rationale":"one sentence"}\n'
        f"Existing IDs:\n{id_excerpt}\n"
        f"Title: {item.title}\n"
        f"Source: {item.source_type}:{item.source_ref}\n"
        f"Text:\n{item.raw_text}\n"
    )


def draft_prompt(items: Sequence[IntakeItem], id_excerpt: str) -> str:
    """Ask the catalog curator for one planned candidate batch."""
    ideas = [
        {"title": item.title, "source_ref": item.source_ref, "text": item.raw_text}
        for item in items
    ]
    rendered = json.dumps(ideas, indent=2)
    return (
        "You are the catalog_curator role using catalog-entry-onboarding.\n"
        "Emit one JSON object containing a single planned candidate batch.\n"
        "Use skills, roles, tools, or models arrays. Set status to planned.\n"
        "Set is_core to false on every skill. Use a new identifier that is absent "
        "from the existing IDs. Phrase every description affirmatively.\n"
        f"Existing IDs:\n{id_excerpt}\n"
        f"Ideas:\n{rendered}\n"
    )


def audit_prompt(batch: Mapping[str, object]) -> str:
    """Ask the structured critic for one compact verdict."""
    rendered = json.dumps(batch, indent=2, sort_keys=True)
    return (
        "You are the structured_critic_checker role.\n"
        "Review this planned catalog batch for schema shape, unique IDs, and affirmative wording.\n"
        "Reply with one JSON object: "
        '{"verdict":"approved","plain_english_summary":"one sentence"}\n'
        'Use verdict "changes_requested" when the batch still needs a schema field.\n'
        f"Batch:\n{rendered}\n"
    )


def repair_prompt(batch: Mapping[str, object], findings: Sequence[str]) -> str:
    """Ask for one strict JSON repair of a schema-rejected batch."""
    rendered = json.dumps(batch, indent=2, sort_keys=True)
    notes = "\n".join(f"- {item}" for item in findings)
    return (
        "You are applying strict-json-self-repair.\n"
        "Return one corrected planned candidate batch JSON object.\n"
        "Keep status planned, keep skill is_core false, and include every required field.\n"
        f"Validation findings:\n{notes}\n"
        f"Previous batch:\n{rendered}\n"
    )
