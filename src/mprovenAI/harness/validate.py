"""Deterministic JSON Schema validation for microstep decisions and Ledger state.

Validates candidate handler outputs against ``catalogs/schemas/step_decision.json``
(aligned with ``catalogs/schemas/compact_ledger_delta.json``) and validates Ledger state
against ``catalogs/schemas/ledger.json`` ahead of atomic commit.
"""

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.gates import (
    conversation_history_hits,
    negative_framing_detector,
    stateful_drift_detector,
    structural_validator,
)

STEP_DECISION_SCHEMA_PATH = Path("catalogs/schemas/step_decision.json")
LEDGER_SCHEMA_PATH = Path("catalogs/schemas/ledger.json")
NON_BLANK_FIELDS: tuple[str, ...] = ("phase_delta", "handoff_summary", "next_step")
STEP_DECISION_TEXT_FIELDS: tuple[str, ...] = ("handoff_summary", "next_step")


def load_schema(schema_path: Path = STEP_DECISION_SCHEMA_PATH) -> dict[str, Any]:
    """Load a JSON schema document from disk using explicit UTF-8 encoding."""
    data = json.loads(schema_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Schema at {schema_path} must be a JSON object")
    return data


def _is_json_integer(value: Any) -> bool:
    """Return True when ``value`` is an integer excluding booleans."""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_json_number(value: Any) -> bool:
    """Return True when ``value`` is an int or float excluding booleans."""
    return isinstance(value, int | float) and not isinstance(value, bool)


TYPE_CHECKERS: dict[str, Callable[[Any], bool]] = {
    "string": lambda value: isinstance(value, str),
    "array": lambda value: isinstance(value, list),
    "object": lambda value: isinstance(value, dict),
    "integer": _is_json_integer,
    "number": _is_json_number,
    "boolean": lambda value: isinstance(value, bool),
    "null": lambda value: value is None,
}


def _matches_json_type(value: Any, expected_type: str) -> bool:
    """Return True when ``value`` matches a JSON Schema primitive or container type."""
    checker = TYPE_CHECKERS.get(expected_type)
    return True if checker is None else checker(value)


def _check_type(field: str, value: Any, expected_type: Any) -> str | None:
    """Validate ``value`` against a single JSON Schema type name or union type list."""
    if isinstance(expected_type, str) and not _matches_json_type(value, expected_type):
        return f"{field}: expected {expected_type}"
    if isinstance(expected_type, list) and not any(
        isinstance(item_type, str) and _matches_json_type(value, item_type)
        for item_type in expected_type
    ):
        return f"{field}: expected one of {expected_type}"
    return None


def _check_numeric_bounds(field: str, value: Any, prop_schema: Mapping[str, Any]) -> list[str]:
    """Validate ``minimum`` and ``maximum`` bounds on JSON numbers."""
    if not _is_json_number(value):
        return []
    errors: list[str] = []
    minimum = prop_schema.get("minimum")
    if _is_json_number(minimum) and value < minimum:
        errors.append(f"{field}: value below minimum {minimum}")
    maximum = prop_schema.get("maximum")
    if _is_json_number(maximum) and value > maximum:
        errors.append(f"{field}: value above maximum {maximum}")
    return errors


def _check_array_value(field: str, value: list[Any], prop_schema: Mapping[str, Any]) -> list[str]:
    """Validate array ``minItems`` bounds and element schemas."""
    errors: list[str] = []
    min_items = prop_schema.get("minItems")
    if isinstance(min_items, int) and not isinstance(min_items, bool) and len(value) < min_items:
        errors.append(f"{field}: length below {min_items}")
    item_schema = prop_schema.get("items")
    if isinstance(item_schema, Mapping):
        for index, item in enumerate(value):
            errors.extend(_validate_value(f"{field}[{index}]", item, item_schema))
    return errors


def _validate_value(field: str, value: Any, prop_schema: Mapping[str, Any]) -> list[str]:
    """Validate a single property value against its JSON Schema constraints."""
    type_error = _check_type(field, value, prop_schema.get("type"))
    if type_error is not None:
        return [type_error]

    errors: list[str] = _check_numeric_bounds(field, value, prop_schema)

    if isinstance(value, str):
        min_length = prop_schema.get("minLength")
        if isinstance(min_length, int) and len(value) < min_length:
            errors.append(f"{field}: length below {min_length}")

    allowed = prop_schema.get("enum")
    if isinstance(allowed, list) and value not in allowed:
        errors.append(f"{field}: value outside allowed enum {allowed}")

    if isinstance(value, list):
        errors.extend(_check_array_value(field, value, prop_schema))

    has_object_rules = any(
        key in prop_schema for key in ("properties", "required", "additionalProperties")
    )
    if isinstance(value, dict) and has_object_rules:
        nested_errors = validate_payload(value, prop_schema)
        errors.extend(f"{field}.{err}" for err in nested_errors)

    return errors


def _collect_field_errors(payload: Mapping[str, Any], properties: Mapping[str, Any]) -> list[str]:
    """Validate declared property values against their property schemas."""
    errors: list[str] = []
    for field, value in payload.items():
        prop_schema = properties.get(field)
        if isinstance(prop_schema, Mapping):
            errors.extend(_validate_value(field, value, prop_schema))
    return errors


def _validate_additional_properties(
    payload: Mapping[str, Any],
    properties: Mapping[str, Any],
    additional: Any,
) -> list[str]:
    """Validate payload keys outside ``properties`` against ``additionalProperties``."""
    if additional is False:
        extra = sorted(key for key in payload if key not in properties)
        return [f"unexpected extra field: {field}" for field in extra]
    if isinstance(additional, Mapping):
        errors: list[str] = []
        for key, value in payload.items():
            if key not in properties:
                errors.extend(_validate_value(key, value, additional))
        return errors
    return []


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
    if isinstance(properties, Mapping):
        errors.extend(
            _validate_additional_properties(
                payload,
                properties,
                schema.get("additionalProperties", True),
            )
        )
        errors.extend(_collect_field_errors(payload, properties))

    return errors


def build_step_decision(
    phase_delta: str,
    handoff_summary: str,
    *,
    artifacts_added: Sequence[str] = (),
    decision_status: str | None = None,
    next_step: str | None = None,
) -> dict[str, Any]:
    """Build a canonical step-decision payload matching ``catalogs/schemas/step_decision.json``."""
    decision: dict[str, Any] = {
        "phase_delta": phase_delta,
        "artifacts_added": list(artifacts_added),
        "handoff_summary": handoff_summary,
    }
    if decision_status is not None:
        decision["decision_status"] = decision_status
    if next_step is not None:
        decision["next_step"] = next_step
    return decision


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
        artifacts = payload.get("artifacts_added")
        if isinstance(artifacts, list):
            for index, item in enumerate(artifacts):
                if isinstance(item, str) and item and not item.strip():
                    errors.append(f"artifacts_added[{index}]: blank whitespace text")
    return errors


def check_step_decision_text_gates(delta: Mapping[str, Any]) -> str | None:
    """Run framing, drift, and history gates on step-decision text fields."""
    output_text = " ".join(
        str(delta[field])
        for field in STEP_DECISION_TEXT_FIELDS
        if field in delta and isinstance(delta[field], str)
    )
    output_checks = [
        ("negative framing in output", negative_framing_detector(output_text)),
        ("stateful drift in output", stateful_drift_detector(output_text)),
        ("conversation history in output", conversation_history_hits(output_text)),
    ]
    for label, hits in output_checks:
        if hits:
            return f"{label}: {hits}"
    return None


def evaluate_step_decision(
    delta: Any,
    schema_path: Path = STEP_DECISION_SCHEMA_PATH,
) -> dict[str, Any]:
    """Run schema validation and deterministic output gates on a step decision."""
    validation_errors = validate_step_decision(delta, schema_path=schema_path)
    if validation_errors:
        return {
            "status": "blocked",
            "reason": f"schema validation failed: {validation_errors}",
            "errors": validation_errors,
        }

    text_gate_reason = check_step_decision_text_gates(delta)
    if text_gate_reason is not None:
        return {
            "status": "blocked",
            "reason": text_gate_reason,
            "errors": [text_gate_reason],
        }

    return {"status": "valid", "reason": None, "errors": []}


def validate_ledger_state(
    payload: Any,
    schema_path: Path = LEDGER_SCHEMA_PATH,
) -> list[str]:
    """Validate a Ledger state object against ``catalogs/schemas/ledger.json``."""
    schema = load_schema(schema_path)
    errors = validate_payload(payload, schema)
    if not isinstance(payload, dict):
        return errors

    phase = payload.get("phase")
    if isinstance(phase, str) and not phase.strip():
        errors.append("phase: blank whitespace text")

    attempt_counts = payload.get("attempt_counts")
    if isinstance(attempt_counts, dict):
        for step_key, count in attempt_counts.items():
            if not isinstance(step_key, str) or not step_key.strip():
                errors.append("attempt_counts: blank step key")
            if not _is_json_integer(count) or count < 0:
                errors.append(f"attempt_counts[{step_key!r}]: expected non-negative integer")

    return errors
