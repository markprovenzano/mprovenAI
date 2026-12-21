"""Deterministic zero-token exporter for ``docs/INGESTION_CONTRACT.md``."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.ingest_parts.sanitizer import BATCH_LIST_KEYS, BATCH_META_KEYS
from adapters.ingest_parts.specs import SUPPORTED_INGEST_ENTITIES, EntityCatalogSpec
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.gates import NEGATIVE_TERMS

CONTRACT_RELATIVE_PATH = Path("docs/INGESTION_CONTRACT.md")

_ENTITY_SKELETONS: dict[str, dict[str, Any]] = {
    "skills": {
        "skill_id": "example-planned-skill",
        "description": "Concise affirmative summary of what this skill accomplishes.",
        "file_path": None,
        "is_core": False,
        "purpose": "Affirmative statement of the inline skill goal.",
        "context_requirements": [
            "Read only the projected slice and required target inputs.",
        ],
        "output_contract": [
            "Emit one schema-valid primary output with a compact handoff summary.",
        ],
        "exit_condition": (
            "Primary JSON output passes schema validation and deterministic gates cleanly."
        ),
        "applies_to_harnesses": ["dev"],
        "status": "planned",
        "version": "0.1.0",
        "steps": ["review"],
    },
    "roles": {
        "role_id": "example_planned_role",
        "role_name": "Example Planned Role",
        "description": "Concise affirmative summary of this stateless role.",
        "perspective": "Focused viewpoint applied while executing this role.",
        "assigned_checks": ["negative_framing_detector", "catalog_integrity_check"],
        "tone_profile": "affirmative_concise",
        "verbosity_level": "compact",
        "thinking_protocol": "single_primary_output",
        "bias_mitigations": ["enforce_projected_slice_only"],
        "status": "planned",
    },
    "tools": {
        "tool_id": "example-planned-tool",
        "category": "code_analysis",
        "adapter_type": "cli",
        "mcp_server": None,
        "input_schema": {"type": "object", "properties": {"target": {"type": "string"}}},
        "output_schema": {"type": "object", "properties": {"findings": {"type": "array"}}},
        "return_truncation_limit": 4000,
        "mutability": "read_only",
        "reversible": True,
        "requires_confirmation": False,
        "timeout_ms": 15000,
        "retry_policy": {"max_retries": 0, "backoff_strategy": "none", "base_delay_ms": 0},
        "cacheable": True,
        "rate_limit": {"requests_per_minute": 0, "burst_limit": 0},
        "status": "planned",
        "description": "Concise affirmative summary of this planned tool.",
    },
    "models": {
        "model_id": "example_planned_model",
        "provider": "local_gpu",
        "adapter_type": "openai_compatible",
        "endpoint_url": "http://localhost:8080/v1",
        "upstream_model": "example-model-id",
        "api_path": "/v1/chat/completions",
        "health_paths": ["/v1/models", "/models"],
        "auth_header": None,
        "auth_scheme": None,
        "fallback_chain": [],
        "context_window": 16384,
        "max_input_tokens": 12288,
        "max_output_tokens": 4096,
        "context_tier": "small",
        "supports_structured_outputs": True,
        "supports_tool_calling": True,
        "supports_vision": False,
        "reasoning_effort": "none",
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "tier": "local",
        "privacy_tier": "local_only",
        "rpm_limit": 0,
        "tpm_limit": 0,
        "temperature": 0.0,
        "top_p": 1.0,
        "stop_sequences": [],
        "timeout_seconds": 120,
        "secret_ref": None,
        "delegation_tier": "standard_balanced",
        "schema_maturity": "provisional",
        "status": "planned",
        "description": "Concise affirmative summary of this planned model slot.",
    },
}

_INLINE_EXTRA_NOTES: dict[str, list[str]] = {
    "skills": [
        "- Inline skill required fields (`file_path: null`): "
        "`purpose` (string), `exit_condition` (string), "
        "`context_requirements` (non-empty JSON array of strings).",
    ],
}


def _read_json(path: Path) -> Mapping[str, Any]:
    """Return a JSON object from ``path``, or an empty mapping when it is absent."""
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, Mapping) else {}


def _collection_item_schema(schema: Mapping[str, Any], collection_key: str) -> Mapping[str, Any]:
    """Return the Draft 2020-12 item schema for one catalog collection."""
    properties = schema.get("properties")
    if not isinstance(properties, Mapping):
        return {}
    collection = properties.get(collection_key)
    if not isinstance(collection, Mapping):
        return {}
    items = collection.get("items")
    return items if isinstance(items, Mapping) else {}


def _enum_lines(node: Mapping[str, Any], prefix: str) -> list[str]:
    """Collect deterministic enum lines from a schema object."""
    properties = node.get("properties")
    if not isinstance(properties, Mapping):
        return []
    lines: list[str] = []
    for key in sorted(str(name) for name in properties):
        spec = properties.get(key)
        if not isinstance(spec, Mapping):
            continue
        path = f"{prefix}{key}"
        enum = spec.get("enum")
        if isinstance(enum, list) and enum:
            rendered = ", ".join(json.dumps(item, sort_keys=True) for item in enum)
            lines.append(f"- `{path}`: {rendered}")
        if "properties" in spec:
            lines.extend(_enum_lines(spec, f"{path}."))
        items = spec.get("items")
        if isinstance(items, Mapping):
            lines.extend(_enum_lines(items, f"{path}[]."))
    return lines


def _required_line(item_schema: Mapping[str, Any]) -> str:
    """Render the required field list for one entity item schema."""
    required = item_schema.get("required")
    if not isinstance(required, list) or not required:
        return "- Required fields: the item schema lists none at the collection root."
    names = ", ".join(f"`{name}`" for name in required)
    return f"- Required fields: {names}"


def _catalog_ids(workspace: Path, spec: EntityCatalogSpec) -> list[str]:
    """Return sorted existing IDs for one ingest entity catalog."""
    payload, err = load_catalog_payload(workspace / "catalogs" / spec.target_catalog)
    if err is not None or not isinstance(payload, Mapping):
        return []
    rows = payload.get(spec.collection_key)
    if not isinstance(rows, list):
        return []
    found: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        raw = row.get(spec.id_field)
        if isinstance(raw, str) and raw.strip():
            found.add(raw.strip())
    return sorted(found)


def _envelope_section() -> list[str]:
    """Render the batch envelope from the ingest sanitizer key lists."""
    meta = ", ".join(f"`{key}`" for key in BATCH_META_KEYS)
    lists = ", ".join(f"`{key}`" for key in BATCH_LIST_KEYS)
    entities = ", ".join(f"`{key}`" for key in sorted(SUPPORTED_INGEST_ENTITIES))
    return [
        "## Envelope",
        "",
        "Submit one JSON object.",
        "",
        f"- Optional metadata keys: {meta}",
        f"- Candidate list keys: {lists}",
        f"- Entity collection keys: {entities}",
        "- New entries use `status` `planned`. Newly ingested skills use `is_core` false.",
        "- A `candidates`, `entries`, or `records` item is a JSON object whose identifier field",
        "  selects the entity, or an object that names `entity_type` and carries `entry`.",
        "- An entity collection is an array of flat entries for that catalog.",
    ]


def _framing_section() -> list[str]:
    """Render affirmative framing rules from the deterministic detector phrase list."""
    phrases = ", ".join(f"`{term}`" for term in sorted(NEGATIVE_TERMS))
    return [
        "## Positive framing",
        "",
        "Write summaries, descriptions, purposes, and instructions with affirmative wording.",
        f"Deterministic framing checks flag these phrases: {phrases}.",
        "Keep raw credentials outside the batch and record only `secret://` logical references.",
    ]


def _skeleton_lines(entity_type: str) -> list[str]:
    """Render one compact JSON skeleton code block for ``entity_type``."""
    skeleton = _ENTITY_SKELETONS.get(entity_type)
    if not isinstance(skeleton, Mapping):
        return []
    body = json.dumps({entity_type: [skeleton]}, indent=2)
    return [
        "- JSON skeleton:",
        "",
        "```json",
        *body.splitlines(),
        "```",
    ]


def _entity_section(workspace: Path, spec: EntityCatalogSpec) -> list[str]:
    """Render required fields, inline notes, enums, and JSON skeleton for one entity."""
    schema_path = workspace / "catalogs" / "schemas" / spec.target_catalog
    item_schema = _collection_item_schema(_read_json(schema_path), spec.collection_key)
    title_fields = ", ".join(f"`{name}`" for name in spec.title_fields)
    lines = [
        f"### {spec.entity_type}",
        "",
        f"- Catalog: `{spec.target_catalog}`",
        f"- Collection: `{spec.collection_key}`",
        f"- Identifier: `{spec.id_field}`",
        f"- Title fields: {title_fields}",
        _required_line(item_schema),
        *_INLINE_EXTRA_NOTES.get(spec.entity_type, []),
        "- Enums:",
    ]
    enums = _enum_lines(item_schema, "")
    lines.extend(enums or ["- (this item schema publishes no enums)"])
    lines.extend(_skeleton_lines(spec.entity_type))
    return lines


def _retired_model_id_section(workspace: Path) -> list[str]:
    """Render retired model tombstones so external batches stay off removed IDs."""
    payload, err = load_catalog_payload(workspace / "catalogs" / "models_retired.json")
    rows = payload.get("retired_models") if err is None and isinstance(payload, Mapping) else None
    raw = rows if isinstance(rows, list) else []
    ids = sorted(
        {str(r.get("slot_id") or "").strip() for r in raw if isinstance(r, Mapping)} - {""}
    )
    return [f"### models_retired ({len(ids)})", "", *(f"- `{i}`" for i in ids)] if ids else []


def _id_section(workspace: Path, spec: EntityCatalogSpec) -> list[str]:
    """Render the sorted existing IDs for one entity so new batches stay unique."""
    identifiers = _catalog_ids(workspace, spec)
    lines = [f"### {spec.entity_type} ({len(identifiers)})", ""]
    lines.extend(f"- `{item}`" for item in identifiers)
    return lines if identifiers else [*lines, "- (catalog currently publishes zero IDs)"]


def render_ingestion_contract(workspace_root: Path | str) -> str:
    """Render the ingestion contract markdown from schemas, specs, and live IDs."""
    root = Path(workspace_root)
    sections: list[str] = [
        "# Ingestion Contract",
        "",
        "Generated by `python -m adapters.ingest --export-contract`.",
        "Source files: `catalogs/schemas/*.json`, `adapters/ingest_parts/specs.py`,",
        "and the IDs currently stored in the catalogs.",
        "Regenerate this file after schema, spec, or catalog ID changes so Gemini and",
        "NotebookLM batches stay aligned with `main`.",
        "",
        *_envelope_section(),
        "",
        *_framing_section(),
        "",
        "## Supported entities",
        "",
    ]
    entity_blocks = [_entity_section(root, spec) for spec in SUPPORTED_INGEST_ENTITIES.values()]
    id_blocks = [_id_section(root, spec) for spec in SUPPORTED_INGEST_ENTITIES.values()]
    if retired_block := _retired_model_id_section(root):
        id_blocks.append(retired_block)
    sections.extend(_join_blocks(entity_blocks))
    sections.extend(["", "## Existing IDs", ""])
    sections.extend(_join_blocks(id_blocks))
    sections.append("")
    return "\n".join(sections)


def _join_blocks(blocks: list[list[str]]) -> list[str]:
    """Join markdown blocks with a blank line between them."""
    joined: list[str] = []
    for index, block in enumerate(blocks):
        if index:
            joined.append("")
        joined.extend(block)
    return joined


def write_ingestion_contract(
    workspace_root: Path | str, output_path: Path | str | None = None
) -> Path:
    """Write the rendered contract and return the destination path."""
    root = Path(workspace_root)
    dest = Path(output_path) if output_path is not None else root / CONTRACT_RELATIVE_PATH
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(render_ingestion_contract(root), encoding="utf-8", newline="\n")
    return dest


def format_contract_export_summary(destination: Path, workspace_root: Path | str) -> str:
    """Render a compact plain-English card for a written ingestion contract."""
    root = Path(workspace_root)
    try:
        shown = destination.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        shown = str(destination)
    size = destination.stat().st_size if destination.is_file() else 0
    return "\n".join(
        [
            "=== mprovenAI Ingestion Contract ===",
            "Status: written",
            f"Path: {shown}",
            f"Bytes: {size}",
            "Next steps: Share this contract with Gemini or NotebookLM before the next batch.",
        ]
    )


__all__ = [
    "CONTRACT_RELATIVE_PATH",
    "format_contract_export_summary",
    "render_ingestion_contract",
    "write_ingestion_contract",
]
