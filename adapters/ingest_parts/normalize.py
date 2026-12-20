"""Harmless shape normalization for candidate catalog entries ahead of strict validation."""

from __future__ import annotations

from typing import Any

_STRING_LIST_FIELDS: dict[str, tuple[str, ...]] = {
    "skills": (
        "context_requirements",
        "output_contract",
        "applies_to_harnesses",
        "required_capabilities",
        "required_tools",
        "domain_tags",
        "steps",
    ),
    "roles": (
        "assigned_checks",
        "bias_mitigations",
        "allowed_harnesses",
        "required_capabilities",
        "default_skills",
        "allowed_tool_categories",
    ),
    "tools": ("capability_tags",),
    "models": (
        "health_paths",
        "fallback_chain",
        "stop_sequences",
        "capabilities",
        "allowed_harness_types",
    ),
}


def _coerce_string_list(value: Any) -> Any:
    """Coerce a scalar string into a single-item list and trim string elements cleanly."""
    if isinstance(value, str):
        cleaned = value.strip()
        return [cleaned] if cleaned else []
    if isinstance(value, list):
        out: list[Any] = []
        for item in value:
            if isinstance(item, str):
                cleaned = item.strip()
                if cleaned:
                    out.append(cleaned)
            else:
                out.append(item)
        return out
    return value


def normalize_candidate_entry(entity_type: str, entry: dict[str, Any]) -> list[str]:
    """Normalize harmless model formatting slips in place and return coercion notes."""
    notes: list[str] = []
    if (
        entity_type == "skills"
        and isinstance(entry.get("file_path"), str)
        and not entry["file_path"].strip()
    ):
        entry["file_path"] = None
        notes.append("Normalized blank skill file_path to null for inline contract.")
    for field in _STRING_LIST_FIELDS.get(entity_type, ()):
        if field not in entry:
            continue
        raw = entry[field]
        coerced = _coerce_string_list(raw)
        if coerced != raw:
            entry[field] = coerced
            if isinstance(raw, str):
                notes.append(f"Coerced scalar string {field!r} into a single-item array.")
    return notes


__all__ = ["normalize_candidate_entry"]
