"""Source-agnostic candidate batch loader and pre-schema sanitizer."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.ingest_parts.hygiene_guards import evaluate_entry_hygiene_guards
from adapters.ingest_parts.normalize import normalize_candidate_entry
from adapters.ingest_parts.specs import (
    SUPPORTED_INGEST_ENTITIES,
    EntityCatalogSpec,
    infer_entity_type_from_entry,
    normalize_source_label,
    resolve_entity_type,
)
from adapters.sandbox import scan_untrusted_output
from adapters.sandbox_parts.injection import INVISIBLE_CONTROL_CHARS_RE
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.runtime_policy import (
    redact_payload_values,
    redact_sensitive_text,
    scan_payload_sensitive_data,
)

_RESERVED_META_KEYS: frozenset[str] = frozenset(
    {"source", "staging_version", "target_status", "batch_id", "metadata", "notes"}
)
_BATCH_LIST_KEYS: tuple[str, ...] = ("candidates", "entries", "records")
BATCH_META_KEYS: tuple[str, ...] = tuple(sorted(_RESERVED_META_KEYS))
BATCH_LIST_KEYS: tuple[str, ...] = _BATCH_LIST_KEYS


def _parse_json_batch_text(text: str, *, label: str) -> tuple[dict[str, Any] | None, str | None]:
    """Parse raw JSON text and confirm the root payload is a JSON object."""
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        detail = redact_sensitive_text(
            f"{exc.msg} (line {exc.lineno}, col {exc.colno})", redact_pii=True
        )
        return None, f"Malformed JSON in candidate batch ({label}): {detail}"
    if not isinstance(parsed, dict):
        return None, f"Candidate batch ({label}) must be a JSON object at root."
    return parsed, None


def _read_json_batch_file(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read and parse one UTF-8 JSON object file, returning redacted diagnostics on error."""
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        msg = redact_sensitive_text(str(exc), redact_pii=True)
        return None, f"Unable to read candidate batch file {path}: {msg}"
    return _parse_json_batch_text(raw_text, label=str(path))


def _load_batch_from_str(raw: str) -> tuple[dict[str, Any] | None, str | None]:
    """Load a candidate batch from an inline JSON string or file path string."""
    stripped = raw.strip()
    if not stripped:
        return None, "Candidate batch input is empty; provide a JSON object or file path."
    if stripped[0] in "{[":
        return _parse_json_batch_text(stripped, label="inline JSON")
    candidate_path = Path(stripped)
    if candidate_path.is_file():
        return _read_json_batch_file(candidate_path)
    return _parse_json_batch_text(stripped, label=stripped)


def load_candidate_batch(
    source_input: Path | str | Mapping[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    """Load a candidate batch from a mapping, JSON string, or UTF-8 JSON file defensively."""
    if isinstance(source_input, Mapping):
        return dict(source_input), None
    if isinstance(source_input, Path):
        return _read_json_batch_file(source_input)
    if isinstance(source_input, str):
        return _load_batch_from_str(source_input)
    return None, f"Unsupported candidate batch input type {type(source_input).__name__}."


def _reject_item(index: int, entity_type: str, entry_id: str, reason: str) -> dict[str, Any]:
    """Build one compact rejection dictionary."""
    return {"index": index, "entity_type": entity_type, "entry_id": entry_id, "reasons": [reason]}


def _extract_flat_candidate(
    item: Any, index: int
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Normalize one entry from a flat ``candidates``/``entries``/``records`` list."""
    if not isinstance(item, Mapping):
        return None, _reject_item(
            index, "batch", f"item[{index}]", "Each candidate entry must be a JSON object."
        )
    raw_kind = item.get("entity_type") or item.get("target_catalog") or item.get("entry_kind")
    payload = item.get("entry_payload") if "entry_payload" in item else item.get("entry", item)
    entity_type = resolve_entity_type(str(raw_kind)) if raw_kind is not None else None
    if entity_type is None and isinstance(payload, Mapping):
        entity_type = infer_entity_type_from_entry(payload)
    if entity_type is None:
        return None, _reject_item(
            index,
            str(raw_kind or "unknown"),
            str(item.get("entry_id") or f"item[{index}]"),
            "Unsupported or missing entity type; supported types are skills, roles, tools, models.",
        )
    return {"index": index, "entity_type": entity_type, "raw_entry": payload}, None


def _extend_collection(
    key: str,
    value: Any,
    cursor: int,
    extracted: list[dict[str, Any]],
    rejected: list[dict[str, Any]],
) -> int:
    """Append extracted candidates or structural rejections from one batch key."""
    is_seq = isinstance(value, Sequence) and not isinstance(value, str | bytes)
    if key in _BATCH_LIST_KEYS:
        if not is_seq:
            rejected.append(
                _reject_item(cursor, "batch", f"{key}[root]", f"Field {key!r} must be an array.")
            )
            return cursor + 1
        for item in value:
            cand, err = _extract_flat_candidate(item, cursor)
            if err is not None:
                rejected.append(err)
            elif cand is not None:
                extracted.append(cand)
            cursor += 1
        return cursor

    entity_type = resolve_entity_type(key)
    if entity_type is None:
        msg = f"Unsupported batch key {key!r}; use skills, roles, tools, models, or candidates."
        rejected.append(_reject_item(cursor, str(key), f"{key}[root]", msg))
        return cursor + 1
    if not is_seq:
        rejected.append(
            _reject_item(
                cursor, entity_type, f"{entity_type}[root]", f"Collection {key!r} must be an array."
            )
        )
        return cursor + 1
    for item in value:
        extracted.append({"index": cursor, "entity_type": entity_type, "raw_entry": item})
        cursor += 1
    return cursor


def extract_batch_candidates(
    batch_payload: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract normalized candidate records and structural rejections from a batch mapping."""
    extracted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    cursor = 0
    for key, value in batch_payload.items():
        if key in _RESERVED_META_KEYS:
            continue
        cursor = _extend_collection(key, value, cursor, extracted, rejected)
    return extracted, rejected


def _iter_string_leaves(value: Any) -> list[str]:
    """Collect all string leaves recursively from a JSON-like structure."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        leaves: list[str] = []
        for key, item in value.items():
            leaves.extend(_iter_string_leaves(str(key)))
            leaves.extend(_iter_string_leaves(item))
        return leaves
    if isinstance(value, Sequence) and not isinstance(value, bytes):
        leaves = []
        for item in value:
            leaves.extend(_iter_string_leaves(item))
        return leaves
    return []


def _scan_entry_security_and_framing(
    raw_entry: Mapping[str, Any], *, source: str
) -> tuple[list[str], list[dict[str, str]], list[str]]:
    """Run prompt-injection, Unicode obfuscation, secret/PII, framing, and drift checks."""
    reasons: list[str] = []
    injection_findings: list[dict[str, str]] = []
    leaves = _iter_string_leaves(raw_entry)

    if any(INVISIBLE_CONTROL_CHARS_RE.search(text) for text in leaves):
        reasons.append(
            "Contains hidden Unicode or bidirectional control characters; supply plain UTF-8 text."
        )
    scan_result = scan_untrusted_output("\n".join(leaves), source=f"ingest:{source}")
    if not scan_result.get("safe", True):
        raw_findings = scan_result.get("findings", [])
        if isinstance(raw_findings, list):
            injection_findings.extend(item for item in raw_findings if isinstance(item, dict))
        categories = ", ".join(scan_result.get("categories", [])) or "prompt_injection"
        reasons.append(f"Blocked prompt-injection pattern detected ({categories}).")

    sensitive_hits = scan_payload_sensitive_data(raw_entry, check_pii=True)
    if sensitive_hits:
        labels = ", ".join(sorted(set(sensitive_hits)))
        reasons.append(
            f"Contains unredacted secret or personal data ({labels}); reference credentials "
            "exclusively via secret://<adapter>/<scope>/<key>."
        )
    serialized = json.dumps(raw_entry, sort_keys=True)
    if framing_hits := negative_framing_detector(serialized):
        reasons.append(
            f"Uses negative framing terms ({', '.join(framing_hits)}); rewrite affirmatively."
        )
    if stateful_drift_detector(serialized):
        reasons.append(
            "Contains stateful agent drift phrasing; keep instructions stateless and catalog-bound."
        )
    return reasons, injection_findings, sensitive_hits


def _apply_planned_and_scope_defaults(entity_type: str, entry: dict[str, Any]) -> list[str]:
    """Enforce ``status='planned'`` and non-core skill defaults on a copied entry."""
    reasons: list[str] = []
    raw_status = entry.get("status")
    if raw_status is None:
        entry["status"] = "planned"
    elif str(raw_status).strip() != "planned":
        reasons.append(
            f"Newly ingested candidates require status='planned' (received {raw_status!r})."
        )
    if entity_type == "skills":
        raw_core = entry.get("is_core")
        if raw_core is True:
            reasons.append(
                "Newly ingested skills require is_core=false; core invariants are curated manually."
            )
        elif raw_core is None:
            entry["is_core"] = False
        if "file_path" not in entry:
            entry["file_path"] = None
    return reasons


def sanitize_candidate_entry(
    entity_type: str, raw_entry: Any, *, source: str = "manual", index: int = 0
) -> dict[str, Any]:
    """Sanitize one candidate entry and enforce security, framing, and planned defaults."""
    spec = SUPPORTED_INGEST_ENTITIES.get(entity_type)
    if spec is None or not isinstance(raw_entry, Mapping):
        msg = (
            f"Unsupported entity type {entity_type!r}."
            if spec is None
            else f"Candidate entry in {entity_type!r} must be a JSON object."
        )
        return {
            "index": index,
            "entity_type": entity_type,
            "entry_id": f"{entity_type}[{index}]",
            "safe": False,
            "sanitized_entry": None,
            "reasons": [msg],
            "injection_findings": [],
            "sensitive_hits": [],
        }

    raw_id = raw_entry.get(spec.id_field)
    entry_id = (
        redact_sensitive_text(str(raw_id).strip(), redact_pii=True)
        if isinstance(raw_id, str) and raw_id.strip()
        else f"{entity_type}[{index}]"
    )
    reasons, injection_findings, sensitive_hits = _scan_entry_security_and_framing(
        raw_entry, source=source
    )
    sanitized_copy: dict[str, Any] = dict(
        redact_payload_values(copy.deepcopy(dict(raw_entry)), redact_pii=True)
    )
    reasons.extend(_apply_planned_and_scope_defaults(entity_type, sanitized_copy))
    normalize_candidate_entry(entity_type, sanitized_copy)
    hygiene_findings = evaluate_entry_hygiene_guards(
        entity_type, sanitized_copy, id_field=spec.id_field
    )
    reasons.extend(item["message"] for item in hygiene_findings)
    return {
        "index": index,
        "entity_type": entity_type,
        "entry_id": entry_id,
        "safe": not reasons,
        "sanitized_entry": sanitized_copy if not reasons else None,
        "reasons": [redact_sensitive_text(r, redact_pii=True) for r in reasons],
        "hygiene_findings": hygiene_findings,
        "injection_findings": injection_findings,
        "sensitive_hits": sensitive_hits,
    }


__all__ = [
    "SUPPORTED_INGEST_ENTITIES",
    "EntityCatalogSpec",
    "extract_batch_candidates",
    "infer_entity_type_from_entry",
    "load_candidate_batch",
    "normalize_source_label",
    "resolve_entity_type",
    "sanitize_candidate_entry",
]
