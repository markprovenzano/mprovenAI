"""Single-diff scope validation and redacted JSONL audit helpers (acyclic base layer)."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.dogfood_parts.patch_ops import PatchOperation, normalize_patch_operations
from adapters.model_check_parts.reports import _ensure_safe_output_path
from mprovenAI.harness.runtime_policy import redact_payload_values

DEFAULT_ONE_CHANGE_AUDIT_PATH = Path("ledger/one_change_audit.jsonl")
ONE_CHANGE_AUDIT_ENV = "MPROVEN_ONE_CHANGE_AUDIT_PATH"


def resolve_one_change_audit_path(
    explicit: Path | str | None, *, workspace_root: Path = Path(".")
) -> Path | None:
    """Resolve the redacted JSONL audit path strictly outside ``catalogs/``."""
    if explicit is not None:
        return Path(explicit)
    if override := os.environ.get(ONE_CHANGE_AUDIT_ENV, "").strip():
        return Path(override)
    if "unittest" in sys.modules:
        return None
    return Path(workspace_root) / DEFAULT_ONE_CHANGE_AUDIT_PATH


def append_one_change_audit_record(
    record: Mapping[str, Any],
    audit_log_path: Path | str | None,
    *,
    catalogs_dir: Path | None = None,
) -> str | None:
    """Append one redacted JSONL audit entry strictly outside ``catalogs/``."""
    if audit_log_path is None:
        return None
    safe_target = _ensure_safe_output_path(audit_log_path, catalogs_dir=catalogs_dir)
    safe_target.parent.mkdir(parents=True, exist_ok=True)
    redacted = dict(redact_payload_values(record, redact_pii=True))
    line = json.dumps(redacted, sort_keys=True) + "\n"
    with safe_target.open("a", encoding="utf-8") as handle:
        handle.write(line)
    return str(safe_target)


def validate_single_change_scope(
    patches: Sequence[PatchOperation | Mapping[str, Any]],
    *,
    max_files: int = 1,
) -> tuple[bool, list[str], str | None]:
    """Confirm candidate patches isolate one bounded change within ``max_files``."""
    normalized, errors = normalize_patch_operations(patches)
    if errors:
        return False, [], "; ".join(errors)
    distinct_paths = list(dict.fromkeys(op.path.replace("\\", "/").strip() for op in normalized))
    cap = max(1, int(max_files))
    if len(distinct_paths) > cap:
        joined = ", ".join(distinct_paths)
        return (
            False,
            distinct_paths,
            f"Single-change scope limit exceeded: {len(distinct_paths)} files ({joined}) "
            f"exceeds max_files={cap}; split into one isolated diff per experiment.",
        )
    return True, distinct_paths, None


def build_attempt_record(
    idx: int, plan: str, status: str, draft: Mapping[str, Any], **kw: Any
) -> dict[str, Any]:
    """Build one redacted-ready attempt summary record including drafter provenance."""
    raw_att = draft.get("attempted_models")
    attempted = (
        [str(m) for m in raw_att if str(m).strip()]
        if isinstance(raw_att, Sequence) and not isinstance(raw_att, str | bytes)
        else []
    )
    slot_val = draft.get("drafter_slot_id")
    slot = str(slot_val).strip() if isinstance(slot_val, str) and slot_val.strip() else None
    return {
        "attempt": idx,
        "plan": plan,
        "drafter_slot_id": slot,
        "attempted_models": attempted,
        "routing_feedback_applied": bool(draft.get("routing_feedback_applied", False)),
        "patch_applied": bool(kw.get("applied", False)),
        "changed_files": list(kw.get("changed", ())),
        "policy_violations": list(kw.get("violations", ())),
        "verification_status": status,
        "failure_summary": str(kw.get("failure", "")),
        "rolled_back": bool(kw.get("rolled_back", False)),
    }


def check_dogfood_single_diff(
    patches: Any,
    *,
    single_diff_only: bool,
    max_changed_files: int | None = None,
) -> str | None:
    """Return a retryable violation message when a dogfood draft exceeds its single-diff cap."""
    if not single_diff_only and max_changed_files is None:
        return None
    cap = max(1, int(max_changed_files)) if max_changed_files is not None else 1
    if not isinstance(patches, Sequence) or isinstance(patches, str | bytes):
        return None
    ok, _paths, err = validate_single_change_scope(patches, max_files=cap)
    return None if ok else (err or "Single-diff scope limit exceeded.")


def record_dogfood_one_change_audit(  # noqa: PLR0913
    result: dict[str, Any],
    *,
    task_prompt: str,
    workspace_root: Path,
    audit_log_path: Path | str | None = None,
    single_diff_only: bool = False,
    catalogs_dir: Path | None = None,
) -> dict[str, Any]:
    """Persist a redacted one-change audit record outside ``catalogs/`` when active."""
    if not single_diff_only and audit_log_path is None:
        return result
    resolved = resolve_one_change_audit_path(audit_log_path, workspace_root=workspace_root)
    if resolved is None:
        return result
    status = str(result.get("status") or "unknown")
    reverted = bool(result.get("rolled_back", False))
    reasons: list[str] = []
    if status != "ready_for_approval":
        summary = str(result.get("summary") or "").strip()
        if summary:
            reasons.append(summary)
    record: dict[str, Any] = {
        "timestamp_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": "dogfood",
        "change_description": task_prompt.strip(),
        "status": "reverted" if reverted and status != "ready_for_approval" else status,
        "reverted": reverted,
        "changed_files": list(result.get("changed_files") or ()),
        "regression_reasons": reasons,
        "catalogs_mutated": False,
        "approval_required": True,
    }
    written = append_one_change_audit_record(record, resolved, catalogs_dir=catalogs_dir)
    updated = dict(result)
    updated["one_change_audit_path"] = written
    return updated


__all__ = [
    "DEFAULT_ONE_CHANGE_AUDIT_PATH",
    "ONE_CHANGE_AUDIT_ENV",
    "append_one_change_audit_record",
    "build_attempt_record",
    "check_dogfood_single_diff",
    "record_dogfood_one_change_audit",
    "resolve_one_change_audit_path",
    "validate_single_change_scope",
]
