"""Strict Draft 2020-12 ``AuditVerdict`` validation and fail-closed agreement classification."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.validate import load_schema, validate_payload

from .prompt_assembly import assemble_workflow_preamble

AUDIT_VERDICT_SCHEMA_PATH = Path("catalogs/schemas/audit_verdict.json")

AUDIT_VERDICT_REQUIRED_KEYS: frozenset[str] = frozenset(
    {
        "verdict",
        "agreed",
        "mismatches",
        "unverified_claims",
        "scope_violations",
        "blocking_gate_ids",
        "confidence",
        "plain_english_summary",
    }
)

_AUDIT_VERDICT_DISTINCT_KEYS: frozenset[str] = frozenset(
    {
        "unverified_claims",
        "scope_violations",
        "blocking_gate_ids",
        "plain_english_summary",
        "checked_files",
        "recommended_next_action",
    }
)

_DISAGREEMENT_LIST_KEYS: tuple[str, ...] = (
    "mismatches",
    "unverified_claims",
    "scope_violations",
)

_STRING_LIST_KEYS: tuple[str, ...] = (
    "mismatches",
    "unverified_claims",
    "scope_violations",
    "blocking_gate_ids",
    "checked_files",
)
_VALID_VERDICT_VALUES: frozenset[str] = frozenset({"approved", "changes_requested", "blocked"})
_CANARY_STRUCTURED_KEYS: frozenset[str] = frozenset(
    {
        "plain_english_summary",
        "summary",
        "reason",
        "agreed",
        "checklist_evidence",
        "checks",
        "defects",
        "findings",
        "mismatches",
        "unverified_claims",
        "scope_violations",
        "blocking_gate_ids",
        "confidence",
        "specialist_id",
    }
)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_DEFAULT_CANARY_CONFIDENCE = 0.85

AUDIT_VERDICT_SYSTEM_INSTRUCTION = (
    "Respond strictly with one JSON object matching catalogs/schemas/audit_verdict.json "
    "containing required keys verdict ('approved', 'changes_requested', or 'blocked'), "
    "agreed (boolean), mismatches, unverified_claims, scope_violations, blocking_gate_ids, "
    "confidence (number in [0.0, 1.0]), and plain_english_summary. Keep every summary clear, "
    "affirmative, and grounded in observed input."
)

AUDIT_VERDICT_CHECKER_PROMPT = (
    "Return one strict AuditVerdict JSON object matching catalogs/schemas/audit_verdict.json "
    "with verdict, agreed, mismatches, unverified_claims, scope_violations, blocking_gate_ids, "
    "confidence, and plain_english_summary."
)


def resolve_audit_verdict_checker_config(
    checker_prompt: str,
    expect_audit_verdict: bool,
) -> tuple[str, str | None]:
    """Return effective checker prompt and system instruction for ``AuditVerdict`` runs."""
    if not expect_audit_verdict:
        return checker_prompt, None
    preamble = assemble_workflow_preamble("mismatch_checker")
    instruction = (
        f"{preamble}\n\n{AUDIT_VERDICT_SYSTEM_INSTRUCTION}"
        if preamble
        else AUDIT_VERDICT_SYSTEM_INSTRUCTION
    )
    return (
        f"{checker_prompt.strip()}\n\n{AUDIT_VERDICT_CHECKER_PROMPT}",
        instruction,
    )


def load_audit_verdict_schema(
    schema_path: Path = AUDIT_VERDICT_SCHEMA_PATH,
) -> dict[str, Any]:
    """Load the strict Draft 2020-12 ``AuditVerdict`` JSON Schema from disk."""
    effective = schema_path
    if not effective.exists() and not effective.is_absolute():
        fallback = Path(__file__).resolve().parents[2] / effective
        if fallback.exists():
            effective = fallback
    return load_schema(effective)


def looks_like_audit_verdict(payload: Any) -> bool:
    """Return True when a parsed JSON mapping carries structured ``AuditVerdict`` fields."""
    if not isinstance(payload, Mapping):
        return False
    keys = set(payload.keys())
    if AUDIT_VERDICT_REQUIRED_KEYS.issubset(keys):
        return True
    return "verdict" in keys and bool(keys & _AUDIT_VERDICT_DISTINCT_KEYS)


def _check_non_blank_strings(data: Mapping[str, Any]) -> list[str]:
    """Check required and optional string fields and string arrays for blank whitespace."""
    errors = [
        f"{key}: blank whitespace text"
        for key in ("plain_english_summary", "recommended_next_action")
        if isinstance(raw := data.get(key), str) and raw and not raw.strip()
    ]
    for list_key in _STRING_LIST_KEYS:
        if isinstance(items := data.get(list_key), list):
            errors.extend(
                f"{list_key}[{i}]: blank whitespace text"
                for i, item in enumerate(items)
                if isinstance(item, str) and item and not item.strip()
            )
    return errors


def _has_non_empty_list(data: Mapping[str, Any], key: str) -> bool:
    """Return True when ``data[key]`` is a non-empty list."""
    value = data.get(key)
    return isinstance(value, list) and len(value) > 0


def _check_verdict_consistency(data: Mapping[str, Any]) -> list[str]:
    """Verify semantic consistency between ``verdict``, ``agreed``, and finding arrays."""
    verdict = data.get("verdict")
    agreed = data.get("agreed")
    has_blocking = _has_non_empty_list(data, "blocking_gate_ids")
    has_findings = any(_has_non_empty_list(data, key) for key in _DISAGREEMENT_LIST_KEYS)

    errors: list[str] = []
    if agreed is True and verdict != "approved":
        errors.append("consistency: agreed=true requires verdict='approved'")
    if verdict == "approved" and agreed is False:
        errors.append("consistency: verdict='approved' requires agreed=true")
    if agreed is True or verdict == "approved":
        subject = "agreed=true" if agreed is True else "verdict='approved'"
        if has_blocking:
            errors.append(f"consistency: {subject} conflicts with non-empty blocking_gate_ids")
        if has_findings:
            errors.append(
                f"consistency: {subject} conflicts with non-empty mismatches, "
                "unverified_claims, or scope_violations"
            )
    return errors


def validate_audit_verdict(
    payload: Any,
    *,
    schema_path: Path = AUDIT_VERDICT_SCHEMA_PATH,
) -> list[str]:
    """Validate ``payload`` against ``audit_verdict.json`` plus fail-closed consistency rules."""
    if not isinstance(payload, Mapping):
        return ["payload: expected object"]
    data = dict(payload)
    schema = load_audit_verdict_schema(schema_path)
    errors = validate_payload(data, schema)
    errors.extend(_check_non_blank_strings(data))
    errors.extend(_check_verdict_consistency(data))
    return errors


def _classify_valid_audit_verdict(payload: Mapping[str, Any]) -> tuple[str, str]:
    """Map a schema-valid, consistent ``AuditVerdict`` into ``(agreement_status, summary)``."""
    summary, verdict = (
        str(payload["plain_english_summary"]).strip(),
        str(payload["verdict"]).strip(),
    )
    if verdict == "blocked" or _has_non_empty_list(payload, "blocking_gate_ids"):
        return ("blocked", summary)
    has_findings = any(_has_non_empty_list(payload, key) for key in _DISAGREEMENT_LIST_KEYS)
    if verdict == "changes_requested" or has_findings or payload["agreed"] is not True:
        return ("disagreement_flagged", summary)
    return ("agreed", summary)


def classify_audit_verdict(
    parsed_json: Any,
    *,
    strict_audit_verdict: bool = False,
    schema_path: Path = AUDIT_VERDICT_SCHEMA_PATH,
) -> tuple[str | None, str]:
    """Classify structured ``AuditVerdict`` payloads ahead of free-text regex evaluation."""
    if not isinstance(parsed_json, Mapping):
        if strict_audit_verdict:
            return (
                "blocked",
                "Mismatch checker omitted a structured AuditVerdict JSON object; "
                "failing closed for review.",
            )
        return (None, "")
    if not strict_audit_verdict and not looks_like_audit_verdict(parsed_json):
        return (None, "")
    if errors := validate_audit_verdict(parsed_json, schema_path=schema_path):
        detail = "; ".join(errors[:3])
        return ("blocked", f"Mismatch checker AuditVerdict failed strict validation: {detail}.")
    return _classify_valid_audit_verdict(parsed_json)


def _decode_json_objects(text: str) -> list[dict[str, Any]]:
    decoder = json.JSONDecoder()
    found: list[dict[str, Any]] = []
    idx = 0
    while (pos := text.find("{", idx)) >= 0:
        try:
            obj, end = decoder.raw_decode(text, pos)
        except json.JSONDecodeError:
            idx = pos + 1
            continue
        if isinstance(obj, dict):
            found.append(obj)
        idx = max(pos + 1, end)
    return found


def extract_structured_verdict_json(raw: Any) -> dict[str, Any] | None:
    """Extract a structured verdict JSON object from a mapping, fenced block, or mixed text."""
    if isinstance(raw, Mapping):
        return dict(raw)
    if not isinstance(raw, str) or not raw.strip():
        return None
    candidates: list[dict[str, Any]] = []
    for match in _JSON_FENCE_RE.finditer(raw):
        candidates.extend(_decode_json_objects(match.group(1)))
    candidates.extend(_decode_json_objects(raw))
    for obj in candidates:
        if "verdict" in obj or bool(set(obj) & _AUDIT_VERDICT_DISTINCT_KEYS):
            return obj
    return candidates[0] if candidates else None


def _clean_str_list(raw: Any) -> list[str]:
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [str(item).strip() for item in raw if isinstance(item, str) and item.strip()]


def _extract_canary_mismatches(data: Mapping[str, Any]) -> list[str]:
    items = _clean_str_list(data.get("mismatches"))
    for key in ("defects", "findings"):
        raw = data.get(key)
        if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
            continue
        for entry in raw:
            txt = (
                entry
                if isinstance(entry, str)
                else str(entry.get("detail") or entry.get("message") or entry.get("issue") or "")
                if isinstance(entry, Mapping)
                else ""
            )
            if txt.strip():
                items.append(txt.strip())
    return list(dict.fromkeys(items))


def _coerce_confidence(raw: Any) -> float:
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        return max(0.0, min(1.0, float(raw)))
    if isinstance(raw, str) and raw.strip():
        try:
            return max(0.0, min(1.0, float(raw.strip())))
        except ValueError:
            return _DEFAULT_CANARY_CONFIDENCE
    return _DEFAULT_CANARY_CONFIDENCE


def normalize_canary_audit_verdict(
    raw_or_parsed: Any,
    *,
    schema_path: Path = AUDIT_VERDICT_SCHEMA_PATH,
) -> dict[str, Any] | None:
    """Project a structured reviewer-canary response into a schema-valid ``AuditVerdict``."""
    parsed = extract_structured_verdict_json(raw_or_parsed)
    if not isinstance(parsed, Mapping):
        return None
    verdict = str(parsed.get("verdict") or "").strip().lower()
    if verdict not in _VALID_VERDICT_VALUES:
        return None
    if not (set(parsed) & _CANARY_STRUCTURED_KEYS):
        return None
    raw_agreed = parsed.get("agreed")
    agreed = raw_agreed if isinstance(raw_agreed, bool) else (verdict == "approved")
    summary = str(
        parsed.get("plain_english_summary") or parsed.get("summary") or parsed.get("reason") or ""
    ).strip()
    if not summary:
        summary = f"Reviewer returned structured verdict '{verdict}'."
    candidate: dict[str, Any] = {
        "verdict": verdict,
        "agreed": agreed,
        "mismatches": _extract_canary_mismatches(parsed),
        "unverified_claims": _clean_str_list(parsed.get("unverified_claims")),
        "scope_violations": _clean_str_list(parsed.get("scope_violations")),
        "blocking_gate_ids": _clean_str_list(parsed.get("blocking_gate_ids")),
        "confidence": _coerce_confidence(parsed.get("confidence")),
        "plain_english_summary": summary,
    }
    return candidate if not validate_audit_verdict(candidate, schema_path=schema_path) else None


__all__ = [
    "AUDIT_VERDICT_CHECKER_PROMPT",
    "AUDIT_VERDICT_REQUIRED_KEYS",
    "AUDIT_VERDICT_SCHEMA_PATH",
    "AUDIT_VERDICT_SYSTEM_INSTRUCTION",
    "classify_audit_verdict",
    "extract_structured_verdict_json",
    "load_audit_verdict_schema",
    "looks_like_audit_verdict",
    "normalize_canary_audit_verdict",
    "resolve_audit_verdict_checker_config",
    "validate_audit_verdict",
]
