"""Fixture-level candidate gate evaluators and golden-trajectory shadow adapters."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.policy.gate_rules import TEXT_DETECTORS
from mprovenAI.harness.policy.support import _flatten_payload_text
from mprovenAI.harness.validate import load_schema, validate_payload

SUPPORTED_CANARY_GATE_TYPES: frozenset[str] = frozenset(
    {"regex_exclusion", "schema_validation", "python_check"}
)
CanaryEvaluator = Callable[[Mapping[str, Any]], bool | Sequence[str]]


def fixture_text(fixture: Mapping[str, Any]) -> str:
    """Flatten ``text`` and optional ``payload`` fields from one canary fixture."""
    parts: list[str] = []
    raw_text = fixture.get("text")
    if isinstance(raw_text, str) and raw_text:
        parts.append(raw_text)
    raw_payload = fixture.get("payload")
    if isinstance(raw_payload, Mapping):
        parts.append(_flatten_payload_text(raw_payload))
    return " ".join(part for part in parts if part).strip()


def fixture_payload(fixture: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Extract a structured mapping payload from ``payload`` or JSON ``text``."""
    raw_payload = fixture.get("payload")
    if isinstance(raw_payload, Mapping):
        return raw_payload
    raw_text = fixture.get("text")
    if isinstance(raw_text, str) and raw_text.strip().startswith("{"):
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            return None
        if isinstance(parsed, Mapping):
            return parsed
    return None


def _eval_regex_candidate(gate: Mapping[str, Any], text: str) -> tuple[bool, list[str], str | None]:
    hits: list[str] = []
    detector_ref = gate.get("detector_ref")
    if isinstance(detector_ref, str) and detector_ref.strip():
        detector = TEXT_DETECTORS.get(detector_ref.strip())
        if detector is None:
            return False, [], f"unknown detector_ref: {detector_ref}"
        hits.extend(detector(text))
    patterns = gate.get("patterns")
    if isinstance(patterns, list):
        for raw in patterns:
            if not isinstance(raw, str) or not raw:
                return False, [], "invalid non-string regex pattern in candidate gate"
            try:
                if re.search(raw, text, re.IGNORECASE):
                    hits.append(f"matched pattern: {raw}")
            except re.error as exc:
                return False, [], f"invalid regex pattern {raw!r}: {exc}"
    if not detector_ref and not patterns:
        return False, [], "regex_exclusion candidate gate requires detector_ref or patterns"
    return bool(hits), hits, None


def _eval_schema_candidate(
    gate: Mapping[str, Any], payload: Mapping[str, Any] | None, base_dir: Path
) -> tuple[bool, list[str], str | None]:
    schema: Mapping[str, Any] | None = None
    inline = gate.get("schema")
    if isinstance(inline, Mapping):
        schema = inline
    else:
        schema_ref = gate.get("schema_ref")
        if not isinstance(schema_ref, str) or not schema_ref.strip():
            return False, [], "schema_validation candidate gate requires schema_ref or schema"
        ref = Path(schema_ref.strip())
        path = ref if ref.is_absolute() else (base_dir / ref)
        if not path.is_file():
            return False, [], f"missing schema file: {path}"
        try:
            schema = load_schema(path)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return False, [], f"invalid schema ({path}): {exc}"
    if payload is None:
        return True, ["payload: expected JSON object"], None
    errs = validate_payload(dict(payload), schema)
    return bool(errs), errs, None


def _eval_python_candidate(
    gate: Mapping[str, Any], payload: Mapping[str, Any] | None
) -> tuple[bool, list[str], str | None]:
    if payload is None:
        return True, ["payload: expected mapping"], None
    req_field = gate.get("required_field")
    if isinstance(req_field, str) and req_field.strip():
        val = payload.get(req_field.strip())
        missing = val is None or (isinstance(val, str) and not val.strip()) or val == []
        return missing, ([f"missing required_field: {req_field}"] if missing else []), None
    forbidden = gate.get("forbidden_keys")
    if isinstance(forbidden, list) and forbidden:
        hits = [str(k) for k in forbidden if isinstance(k, str) and k in payload]
        return bool(hits), [f"forbidden key: {k}" for k in hits], None
    return False, [], "python_check candidate requires required_field, forbidden_keys, or evaluator"


def evaluate_candidate_gate_on_fixture(
    candidate_gate: Mapping[str, Any],
    fixture: Mapping[str, Any],
    *,
    base_dir: Path = Path("."),
    evaluator: CanaryEvaluator | None = None,
) -> dict[str, Any]:
    """Evaluate one candidate gate against one canary fixture in pure shadow mode."""
    fixture_id = str(fixture.get("fixture_id") or "fixture")
    if evaluator is not None:
        try:
            raw = evaluator(fixture)
        except Exception as exc:  # noqa: BLE001
            return {
                "fixture_id": fixture_id,
                "hit": False,
                "details": [],
                "eval_error": f"evaluator raised {type(exc).__name__}: {exc}",
            }
        if isinstance(raw, bool):
            return {"fixture_id": fixture_id, "hit": raw, "details": [], "eval_error": None}
        details = [str(item) for item in raw]
        return {
            "fixture_id": fixture_id,
            "hit": bool(details),
            "details": details,
            "eval_error": None,
        }

    gate_type = str(candidate_gate.get("gate_type") or "").strip()
    if gate_type not in SUPPORTED_CANARY_GATE_TYPES:
        return {
            "fixture_id": fixture_id,
            "hit": False,
            "details": [],
            "eval_error": f"unsupported candidate gate_type {gate_type!r}",
        }
    if gate_type == "regex_exclusion":
        hit, details, err = _eval_regex_candidate(candidate_gate, fixture_text(fixture))
    elif gate_type == "schema_validation":
        hit, details, err = _eval_schema_candidate(
            candidate_gate, fixture_payload(fixture), base_dir
        )
    else:
        hit, details, err = _eval_python_candidate(candidate_gate, fixture_payload(fixture))
    return {"fixture_id": fixture_id, "hit": hit, "details": details, "eval_error": err}


def trajectory_shadow_fixture(
    candidate_gate: Mapping[str, Any],
    trajectory: Mapping[str, Any],
    *,
    has_custom_evaluator: bool,
) -> dict[str, Any] | None:
    """Adapt a clean ``ADVANCED`` golden trajectory into a shadow pass fixture when applicable."""
    ref_trace = trajectory.get("reference_trace")
    trace: Mapping[str, Any] = ref_trace if isinstance(ref_trace, Mapping) else trajectory
    final_state = str(trace.get("final_state") or "").strip().upper()
    if final_state and final_state != "ADVANCED":
        return None
    tid = str(trajectory.get("trajectory_id") or trace.get("trajectory_id") or "golden_trace")
    gate_type = str(candidate_gate.get("gate_type") or "").strip()
    scope = {
        str(tok).strip()
        for tok in (candidate_gate.get("target_scope") or ())
        if isinstance(tok, str) and tok.strip()
    }
    if has_custom_evaluator or gate_type == "regex_exclusion":
        return {
            "fixture_id": f"golden:{tid}",
            "description": f"Clean golden trajectory {tid}",
            "text": str(trace.get("telemetry_summary") or "").strip(),
            "payload": dict(trace),
        }
    if "golden_trajectory" in scope or "trace" in scope:
        return {
            "fixture_id": f"golden:{tid}",
            "description": f"Clean golden trajectory {tid}",
            "payload": dict(trace),
        }
    embedded = trace.get("step_decision") or trace.get("candidate_payload")
    if isinstance(embedded, Mapping):
        return {
            "fixture_id": f"golden:{tid}",
            "description": f"Clean golden trajectory payload {tid}",
            "payload": dict(embedded),
        }
    return None


__all__ = [
    "SUPPORTED_CANARY_GATE_TYPES",
    "CanaryEvaluator",
    "evaluate_candidate_gate_on_fixture",
    "fixture_payload",
    "fixture_text",
    "trajectory_shadow_fixture",
]
