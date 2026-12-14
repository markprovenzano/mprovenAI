"""Append-only, secret/PII-redacted JSONL logger for ``rl_trajectory_record`` telemetry."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.transport_parts.constants import HTTP_PAYMENT_REQUIRED, HTTP_TOO_MANY_REQUESTS
from mprovenAI.harness.runtime_policy import (
    RL_TRAJECTORY_SCHEMA_PATH,
    redact_payload_values,
    verify_telemetry_redaction,
)
from mprovenAI.harness.validate import load_schema, validate_payload

from .reports import _ensure_safe_output_path

_REPO_ROOT = Path(__file__).resolve().parents[2]


def resolve_trajectory_schema_path(schema_path: Path | str | None = None) -> Path:
    """Resolve the ``rl_trajectory_record.json`` schema path across local and external CWDs."""
    candidate = Path(schema_path) if schema_path is not None else RL_TRAJECTORY_SCHEMA_PATH
    if candidate.exists() or candidate.is_absolute():
        return candidate
    repo_candidate = _REPO_ROOT / candidate
    return repo_candidate if repo_candidate.exists() else candidate


def validate_and_redact_trajectory(
    record: Mapping[str, Any],
    *,
    schema_path: Path | str | None = None,
) -> dict[str, Any]:
    """Redact, schema-validate, and redaction-verify one ``rl_trajectory_record`` mapping."""
    if not isinstance(record, Mapping):
        raise ValueError("rl_trajectory_record requires a JSON object mapping")
    redacted = dict(redact_payload_values(record, redact_pii=True))
    schema = load_schema(resolve_trajectory_schema_path(schema_path))
    schema_errors = validate_payload(redacted, schema)
    if schema_errors:
        raise ValueError(f"invalid rl_trajectory_record emitted: {schema_errors}")
    redaction_hits = verify_telemetry_redaction(redacted, check_pii=True)
    if redaction_hits:
        raise ValueError(f"unredacted telemetry detected: {redaction_hits}")
    return redacted


def append_trajectory_jsonl(
    log_path: Path | str,
    record: Mapping[str, Any],
    *,
    schema_path: Path | str | None = None,
    catalogs_dir: Path | None = None,
) -> str:
    """Redact, validate fail-closed, and append one compact JSONL trajectory line."""
    redacted = validate_and_redact_trajectory(record, schema_path=schema_path)
    target = _ensure_safe_output_path(log_path, catalogs_dir=catalogs_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(redacted, sort_keys=True, separators=(",", ":")) + "\n"
    with target.open("a", encoding="utf-8") as handle:
        handle.write(line)
    return str(target)


def _transport_failure_id(report: Mapping[str, Any] | None) -> str | None:
    """Normalize transport HTTP status or error metadata into a catalog failure_id."""
    if not isinstance(report, Mapping):
        return None
    error = report.get("error")
    if isinstance(error, Mapping):
        code = error.get("status_code")
        if code == HTTP_TOO_MANY_REQUESTS:
            return "rate_limit_exceeded"
        if code == HTTP_PAYMENT_REQUIRED:
            return "billing_required"
        raw_fid = error.get("failure_id")
        if isinstance(raw_fid, str) and raw_fid.strip():
            return raw_fid.strip()
        if code is not None:
            return "model_unavailable"
    return "model_unavailable" if report.get("status") == "error" else None


def collect_loop_failure_ids(
    drafter: Mapping[str, Any],
    checker: Mapping[str, Any] | None,
    gate_summary: Mapping[str, Any],
) -> list[str]:
    """Collect deduplicated transport and gate failure identifiers for RL trajectories."""
    failure_ids: list[str] = []
    for report in (drafter, checker):
        if fid := _transport_failure_id(report):
            failure_ids.append(fid)
    failure_ids.extend(
        item.strip()
        for item in gate_summary.get("failure_ids", [])
        if isinstance(item, str) and item.strip()
    )
    return list(dict.fromkeys(failure_ids))


__all__ = [
    "append_trajectory_jsonl",
    "collect_loop_failure_ids",
    "resolve_trajectory_schema_path",
    "validate_and_redact_trajectory",
]
