"""Atomic JSON writer for staging accepted ``planned`` catalog candidates."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.ingest_parts.specs import SUPPORTED_INGEST_ENTITIES
from mprovenAI.harness.runtime_policy import redact_payload_values, redact_sensitive_text

PLANNED_SHARD_FILENAME = "99_planned_candidates.json"


def build_ingest_report(  # noqa: PLR0913
    *,
    status: str,
    source: str,
    accepted: Sequence[Mapping[str, Any]],
    rejected: Sequence[Mapping[str, Any]],
    warnings: Sequence[Mapping[str, Any]],
    dry_run: bool,
    catalogs_mutated: bool,
    written_files: Sequence[str],
    near_dup: float,
    warn_thresh: float,
    planned_companions: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Assemble and redact the final UI-ready candidate batch ingestion report."""
    accepted_ids = [str(item["entry_id"]) for item in accepted]
    accepted_by_entity: dict[str, list[str]] = {}
    for item in accepted:
        accepted_by_entity.setdefault(str(item["entity_type"]), []).append(str(item["entry_id"]))
    companions_clean = {
        str(k): [str(eid) for eid in v]
        for k, v in (planned_companions or {}).items()
        if isinstance(v, Sequence) and not isinstance(v, str | bytes) and v
    }
    if catalogs_mutated:
        summary = (
            f"Staged {len(accepted_ids)} planned candidate(s) into "
            f"{len(written_files)} catalog file(s)."
        )
    elif status == "validated":
        summary = (
            f"Validated {len(accepted_ids)} planned candidate(s) in dry-run mode "
            "with zero catalog mutations."
        )
    else:
        summary = (
            f"Blocked ingestion batch: {len(rejected)} candidate(s) rejected and "
            f"{len(accepted_ids)} passed checks; zero catalogs mutated."
        )
    report: dict[str, Any] = {
        "status": status,
        "source": source,
        "accepted_count": len(accepted_ids),
        "rejected_count": len(rejected),
        "accepted_ids": accepted_ids,
        "accepted_by_entity": accepted_by_entity,
        "rejected_entries": list(rejected),
        "similarity_warnings": list(warnings),
        "planned_companions": companions_clean,
        "dry_run": dry_run,
        "catalogs_mutated": catalogs_mutated,
        "written_files": list(written_files),
        "near_duplicate_threshold": near_dup,
        "similarity_warning_threshold": warn_thresh,
        "summary": summary,
    }
    return dict(redact_payload_values(report, redact_pii=True))


def build_blocked_batch_report(
    source: str, reason: str, apply: bool, near_dup: float, warn_thresh: float
) -> dict[str, Any]:
    """Return a fail-closed report for malformed, empty, or invalid-threshold batches."""
    rejected = [
        {
            "index": 0,
            "entity_type": "batch",
            "entry_id": "<batch>",
            "reasons": [redact_sensitive_text(reason, redact_pii=True)],
        }
    ]
    return build_ingest_report(
        status="blocked",
        source=source,
        accepted=[],
        rejected=rejected,
        warnings=[],
        dry_run=not apply,
        catalogs_mutated=False,
        written_files=[],
        near_dup=near_dup,
        warn_thresh=warn_thresh,
    )


def _atomic_write_json(target_path: Path, payload: Mapping[str, Any]) -> None:
    """Write ``payload`` cleanly as formatted UTF-8 JSON via sibling temp file replacement."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".ingest_", suffix=".tmp", dir=str(target_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized)
        os.replace(tmp_path, target_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def write_accepted_candidates_atomically(
    workspace_root: Path,
    accepted: Sequence[Mapping[str, Any]],
) -> list[str]:
    """Persist accepted ``planned`` candidates atomically into target shards or catalog files."""
    by_type: dict[str, list[dict[str, Any]]] = {}
    for item in accepted:
        by_type.setdefault(str(item["entity_type"]), []).append(dict(item["entry"]))

    written: list[str] = []
    catalogs_dir = workspace_root / "catalogs"
    for entity_type in sorted(by_type):
        spec = SUPPORTED_INGEST_ENTITIES[entity_type]
        shard_dir = catalogs_dir / Path(spec.target_catalog).stem
        is_sharded = shard_dir.is_dir()
        target_file = (
            shard_dir / PLANNED_SHARD_FILENAME if is_sharded else catalogs_dir / spec.target_catalog
        )
        if target_file.is_file():
            existing_doc = json.loads(target_file.read_text(encoding="utf-8"))
        elif is_sharded:
            existing_doc = {spec.collection_key: []}
        else:
            raise FileNotFoundError(f"Target catalog missing on disk: {target_file}")

        collection = [*existing_doc.get(spec.collection_key, []), *by_type[entity_type]]
        _atomic_write_json(target_file, {**existing_doc, spec.collection_key: collection})
        written.append(target_file.relative_to(workspace_root).as_posix())
    return written
