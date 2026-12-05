"""Deterministic JSON Schema validation for microstep decision payloads.

Validates candidate handler outputs against ``catalogs/schemas/step_decision.json``
(aligned with ``catalogs/schemas/compact_ledger_delta.json``) before Ledger commit.
"""

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from harness.gates import structural_validator

STEP_DECISION_SCHEMA_PATH = Path("catalogs/schemas/step_decision.json")
NON_BLANK_FIELDS: tuple[str, ...] = ("phase_delta", "handoff_summary", "next_step")


def load_schema(schema_path: Path = STEP_DECISION_SCHEMA_PATH) -> dict[str, Any]:
    """Load a JSON schema document from disk using explicit UTF-8 encoding."""
    data = json.loads(schema_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Schema at {schema_path} must be a JSON object")
    return data


def _is_json_integer(value: Any) -> bool:
    """Return True when ``value`` is an integer excluding booleans."""
    return isinstance(value, int) and not isinstance(value, bool)


TYPE_CHECKERS: dict[str, Callable[[Any], bool]] = {
    "string": lambda value: isinstance(value, str),
    "array": lambda value: isinstance(value, list),
    "object": lambda value: isinstance(value, dict),
    "integer": _is_json_integer,
    "boolean": lambda value: isinstance(value, bool),
}


def _matches_json_type(value: Any, expected_type: str) -> bool:
    """Return True when ``value`` matches a JSON Schema primitive or container type."""
    checker = TYPE_CHECKERS.get(expected_type)
    return True if checker is None else checker(value)


def _validate_value(field: str, value: Any, prop_schema: Mapping[str, Any]) -> list[str]:
    """Validate a single property value against its JSON Schema constraints."""
    errors: list[str] = []
    expected_type = prop_schema.get("type")
    if isinstance(expected_type, str) and not _matches_json_type(value, expected_type):
        return [f"{field}: expected {expected_type}"]

    if isinstance(value, str):
        min_length = prop_schema.get("minLength")
        if isinstance(min_length, int) and len(value) < min_length:
            errors.append(f"{field}: length below {min_length}")

    allowed = prop_schema.get("enum")
    if isinstance(allowed, list) and value not in allowed:
        errors.append(f"{field}: value outside allowed enum {allowed}")

    item_schema = prop_schema.get("items")
    if isinstance(value, list) and isinstance(item_schema, Mapping):
        for index, item in enumerate(value):
            errors.extend(_validate_value(f"{field}[{index}]", item, item_schema))

    return errors


def validate_payload(payload: Any, schema: Mapping[str, Any]) -> list[str]:
    """Validate a payload dictionary against a JSON Schema mapping.

    Returns an empty list when valid, or a list of deterministic error strings.
    """
    if not isinstance(payload, dict):
        return ["payload: expected object"]

    errors: list[str] = []
    required = schema.get("required", [])
    if isinstance(required, list):
        missing = structural_validator(payload, [str(key) for key in required])
        errors.extend(f"missing required field: {field}" for field in missing)

    properties = schema.get("properties", {})
    allow_extra = schema.get("additionalProperties", True)
    if allow_extra is False and isinstance(properties, Mapping):
        extra = sorted(key for key in payload if key not in properties)
        errors.extend(f"unexpected extra field: {field}" for field in extra)

    if isinstance(properties, Mapping):
        for field, value in payload.items():
            prop_schema = properties.get(field)
            if isinstance(prop_schema, Mapping):
                errors.extend(_validate_value(field, value, prop_schema))

    return errors


def validate_step_decision(
    payload: Any,
    schema_path: Path = STEP_DECISION_SCHEMA_PATH,
) -> list[str]:
    """Validate a step decision delta against ``catalogs/schemas/step_decision.json``."""
    schema = load_schema(schema_path)
    errors = validate_payload(payload, schema)
    if isinstance(payload, dict):
        for field in NON_BLANK_FIELDS:
            value = payload.get(field)
            if isinstance(value, str) and value and not value.strip():
                errors.append(f"{field}: blank whitespace text")
    return errors