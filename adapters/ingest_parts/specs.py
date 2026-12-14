"""Declarative entity specifications and identifier helpers for catalog ingestion."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

_SOURCE_LABEL_RE = re.compile(r"[^a-z0-9_.-]+")

DEDUP_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "into",
        "onto",
        "are",
        "was",
        "has",
        "have",
        "can",
        "all",
        "one",
        "any",
        "its",
        "via",
        "per",
    }
)


@dataclass(frozen=True)
class EntityCatalogSpec:
    """Declarative metadata mapping one supported entity type to its catalog contract."""

    entity_type: str
    target_catalog: str
    collection_key: str
    id_field: str
    entry_kind: str
    title_fields: tuple[str, ...]
    core_text_fields: tuple[str, ...]
    extra_text_fields: tuple[str, ...]


SUPPORTED_INGEST_ENTITIES: dict[str, EntityCatalogSpec] = {
    "skills": EntityCatalogSpec(
        entity_type="skills",
        target_catalog="skills.json",
        collection_key="skills",
        id_field="skill_id",
        entry_kind="skill",
        title_fields=("skill_id",),
        core_text_fields=("description", "purpose"),
        extra_text_fields=("exit_condition", "steps", "context_requirements", "output_contract"),
    ),
    "roles": EntityCatalogSpec(
        entity_type="roles",
        target_catalog="roles.json",
        collection_key="roles",
        id_field="role_id",
        entry_kind="other",
        title_fields=("role_name", "role_id"),
        core_text_fields=("role_name", "description", "perspective"),
        extra_text_fields=("thinking_protocol", "assigned_checks", "bias_mitigations"),
    ),
    "tools": EntityCatalogSpec(
        entity_type="tools",
        target_catalog="tools.json",
        collection_key="tools",
        id_field="tool_id",
        entry_kind="tool",
        title_fields=("tool_id",),
        core_text_fields=("category", "description"),
        extra_text_fields=("adapter_type", "mcp_server", "capability_tags"),
    ),
    "models": EntityCatalogSpec(
        entity_type="models",
        target_catalog="models.json",
        collection_key="models",
        id_field="model_id",
        entry_kind="model",
        title_fields=("model_id",),
        core_text_fields=("provider", "upstream_model", "description"),
        extra_text_fields=("adapter_type", "delegation_tier", "tier", "capabilities"),
    ),
}

_ENTITY_ALIASES: dict[str, str] = {
    "skill": "skills",
    "skills": "skills",
    "skills.json": "skills",
    "role": "roles",
    "roles": "roles",
    "roles.json": "roles",
    "tool": "tools",
    "tools": "tools",
    "tools.json": "tools",
    "model": "models",
    "models": "models",
    "models.json": "models",
}


def normalize_source_label(source: str | None) -> str:
    """Normalize any pluggable source identifier into a safe lowercase label."""
    cleaned = _SOURCE_LABEL_RE.sub("_", str(source or "").strip().lower()).strip("_")
    return cleaned or "manual"


def resolve_entity_type(raw_type: str | None) -> str | None:
    """Resolve a singular, plural, or catalog filename label into a canonical entity type."""
    if not isinstance(raw_type, str) or not raw_type.strip():
        return None
    return _ENTITY_ALIASES.get(raw_type.strip().lower())


def infer_entity_type_from_entry(entry: Mapping[str, Any]) -> str | None:
    """Infer a supported canonical entity type from an entry's primary identifier field."""
    for entity_type, spec in SUPPORTED_INGEST_ENTITIES.items():
        raw_id = entry.get(spec.id_field)
        if isinstance(raw_id, str) and raw_id.strip():
            return entity_type
    return None
