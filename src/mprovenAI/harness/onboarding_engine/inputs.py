"""Plain-English onboarding input coercion and raw-secret scanning."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from typing import Any

from mprovenAI.harness.code_checks import scan_text_for_pii, scan_text_for_secrets
from mprovenAI.harness.onboarding_engine.support import REDACTED_INPUT_PLACEHOLDER


def _scan_user_inputs_for_sensitive_values(user_inputs: Mapping[str, Any]) -> list[str]:
    """Scan all user input fields for raw secrets or PII without echoing raw values."""
    errors: list[str] = []
    for key, value in user_inputs.items():
        text = json.dumps(value, sort_keys=True) if isinstance(value, dict | list) else str(value)
        secret_hits = scan_text_for_secrets(text)
        if secret_hits:
            errors.append(
                f"field {key!r} contains a raw credential pattern ({secret_hits}); "
                f"value redacted as {REDACTED_INPUT_PLACEHOLDER}. Store credentials in an "
                "external store from catalogs/secrets.json and supply a secret:// reference."
            )
        pii_hits = scan_text_for_pii(text)
        if pii_hits:
            errors.append(
                f"field {key!r} contains sensitive PII ({pii_hits}); "
                f"value redacted as {REDACTED_INPUT_PLACEHOLDER}."
            )
    return errors


def _coerce_string_list(field_name: str, raw_value: Any) -> tuple[Any, str | None]:
    """Coerce a comma-separated string or list into a non-empty list of strings."""
    if isinstance(raw_value, str):
        items = [part.strip() for part in raw_value.split(",") if part.strip()]
    elif isinstance(raw_value, list):
        items = [str(item).strip() for item in raw_value if str(item).strip()]
    else:
        return None, f"field {field_name!r} requires a list or comma-separated text"
    return (items, None) if items else (None, f"field {field_name!r} requires >= 1 item")


def _coerce_scalar_value(
    field_name: str,
    raw_value: Any,
    value_type: str,
) -> tuple[Any, str | None]:
    """Validate scalar boolean, integer, or numeric user inputs."""
    if value_type == "boolean":
        return (
            (raw_value, None)
            if isinstance(raw_value, bool)
            else (
                None,
                f"field {field_name!r} requires a boolean value",
            )
        )
    if value_type == "integer":
        ok = isinstance(raw_value, int) and not isinstance(raw_value, bool)
        return (
            (raw_value, None) if ok else (None, f"field {field_name!r} requires an integer value")
        )
    if value_type == "number":
        ok = isinstance(raw_value, int | float) and not isinstance(raw_value, bool)
        return (
            (float(raw_value), None)
            if ok
            else (
                None,
                f"field {field_name!r} requires a numeric value",
            )
        )
    return raw_value, None


def _coerce_input_value(
    field_name: str,
    raw_value: Any,
    value_type: str,
) -> tuple[Any, str | None]:
    """Validate and coerce one user input value according to its preset ``value_type``."""
    if value_type == "string":
        ok = isinstance(raw_value, str) and bool(raw_value.strip())
        return (
            (raw_value.strip(), None)
            if ok
            else (
                None,
                f"field {field_name!r} requires a non-blank text value",
            )
        )
    if value_type == "string_list":
        return _coerce_string_list(field_name, raw_value)
    return _coerce_scalar_value(field_name, raw_value, value_type)


def _collect_validated_inputs(
    preset: Mapping[str, Any],
    user_inputs: Mapping[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Collect and validate required and optional user inputs declared on ``preset``."""
    resolved: dict[str, Any] = {}
    errors: list[str] = []
    for spec in preset.get("required_user_inputs", []):
        if not isinstance(spec, Mapping):
            continue
        fname = str(spec["field_name"]).strip()
        vtype = str(spec["value_type"]).strip()
        required = bool(spec.get("required", True))
        if fname in user_inputs and user_inputs[fname] is not None:
            coerced, err = _coerce_input_value(fname, user_inputs[fname], vtype)
            if err is not None:
                errors.append(err)
            else:
                resolved[fname] = coerced
        elif "default_value" in spec and spec["default_value"] is not None:
            resolved[fname] = copy.deepcopy(spec["default_value"])
        elif required:
            label = str(spec.get("label", fname))
            example = str(spec.get("example", ""))
            errors.append(f"missing required input {fname!r} ({label}; example: {example})")
    return resolved, errors
