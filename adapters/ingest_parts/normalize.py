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


_LOCAL_MODEL_ADAPTERS: frozenset[str] = frozenset({"ollama", "vllm", "local_subprocess"})
_TOOL_ADAPTER_ALIASES: dict[str, str] = {
    "mcp": "mcp_server",
    "library": "python_library",
    "python": "python_library",
    "api": "http_api",
    "command": "cli",
}


def _ensure_tool_planned_defaults(entry: dict[str, Any], notes: list[str]) -> None:
    """Populate missing safe read-only defaults on planned tools with core identity fields."""
    raw_adapter = entry.get("adapter_type")
    if isinstance(raw_adapter, str) and raw_adapter.strip().lower() in _TOOL_ADAPTER_ALIASES:
        entry["adapter_type"] = _TOOL_ADAPTER_ALIASES[raw_adapter.strip().lower()]
        notes.append("Normalized tool adapter_type alias to canonical enum value.")
    has_core = all(
        isinstance(entry.get(key), str) and str(entry.get(key)).strip()
        for key in ("tool_id", "category", "description")
    )
    if not has_core:
        return
    adapter = str(entry.get("adapter_type") or "").strip().lower()
    if adapter != "mcp_server" and (
        "mcp_server" not in entry
        or (isinstance(entry.get("mcp_server"), str) and not entry["mcp_server"].strip())
    ):
        entry["mcp_server"] = None
        notes.append("Normalized non-MCP tool mcp_server to null.")
    is_mutable = str(entry.get("mutability") or "read_only").strip().lower() == "mutable"
    defaults: dict[str, Any] = {
        "input_schema": {"type": "object", "properties": {}},
        "output_schema": {"type": "object", "properties": {}},
        "return_truncation_limit": 4000,
        "mutability": "mutable" if is_mutable else "read_only",
        "reversible": not is_mutable,
        "requires_confirmation": is_mutable,
        "timeout_ms": 15000,
        "retry_policy": {"max_retries": 0, "backoff_strategy": "none", "base_delay_ms": 0},
        "cacheable": not is_mutable,
        "rate_limit": {"requests_per_minute": 0, "burst_limit": 0},
    }
    for key, default_val in defaults.items():
        if key not in entry:
            entry[key] = default_val
            notes.append(f"Populated planned tool default for {key!r}.")


def _is_local_model_entry(entry: dict[str, Any]) -> bool:
    """Return True when a candidate model entry targets local inference."""
    privacy = str(entry.get("privacy_tier") or "").strip().lower()
    tier = str(entry.get("tier") or "").strip().lower()
    adapter = str(entry.get("adapter_type") or "").strip().lower()
    return privacy == "local_only" or tier == "local" or adapter in _LOCAL_MODEL_ADAPTERS


def _derive_default_capabilities(entry: dict[str, Any]) -> list[str]:
    """Derive deterministic non-empty capability tags for a model entry."""
    tags: list[str] = ["code_generation"]
    if entry.get("supports_structured_outputs") is True:
        tags.append("json_schema_strict")
    if entry.get("supports_tool_calling") is True:
        tags.append("tool_calling")
    delegation = str(entry.get("delegation_tier") or "").strip().lower()
    if delegation == "complex_reasoning" or str(entry.get("tier") or "").lower() == "reasoning":
        tags.append("extended_reasoning")
    if (
        delegation == "extended_synthesis"
        or str(entry.get("context_tier") or "").lower() == "extended"
    ):
        tags.append("long_context_synthesis")
    tags.append("compact_handoff")
    return list(dict.fromkeys(tags))


def _default_quota_policy(entry: dict[str, Any]) -> dict[str, Any]:
    """Build a schema-valid provisional quota_policy for local or cloud models."""
    local = _is_local_model_entry(entry)
    return {
        "daily_token_limit": 0 if local else 1000000,
        "monthly_budget_usd": 0.0 if local else 25.0,
        "daily_request_limit": 0 if local else 500,
        "quota_source": "local_tracker" if local else "provider_header",
    }


def _default_harness_types(entry: dict[str, Any]) -> list[str]:
    """Derive permitted harness_type values from context_tier and delegation_tier."""
    harnesses = ["dev", "prod", "review"]
    if str(entry.get("context_tier") or "").strip().lower() == "extended":
        harnesses.append("crawler")
    delegation = str(entry.get("delegation_tier") or "").strip().lower()
    if delegation in {"complex_reasoning", "extended_synthesis"}:
        harnesses.append("council")
    return harnesses


def _ensure_model_extended_defaults(entry: dict[str, Any], notes: list[str]) -> None:
    """Populate missing provisional extended model fields required across live catalog checks."""
    if not entry.get("capabilities") and entry.get("capabilities") in (None, []):
        entry["capabilities"] = _derive_default_capabilities(entry)
        notes.append("Populated default model capabilities tags.")
    if "quota_policy" not in entry:
        entry["quota_policy"] = _default_quota_policy(entry)
        notes.append("Populated default model quota_policy.")
    if "eval_priors" not in entry:
        entry["eval_priors"] = {
            "schema_adherence_rate": 0.9,
            "gate_pass_rate": 0.85,
            "sample_count": 0,
            "last_evaluated_at": None,
        }
        notes.append("Populated default model eval_priors.")
    if not entry.get("allowed_harness_types") and entry.get("allowed_harness_types") in (None, []):
        entry["allowed_harness_types"] = _default_harness_types(entry)
        notes.append("Populated default model allowed_harness_types.")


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
    if entity_type == "models":
        _ensure_model_extended_defaults(entry, notes)
    elif entity_type == "tools":
        _ensure_tool_planned_defaults(entry, notes)
    return notes


__all__ = ["normalize_candidate_entry"]
