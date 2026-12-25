"""Project append-only eval traces into the derived analytics warehouse."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mprovenAI.harness.runtime_policy import redact_payload_values

from .backend import apply_schema, connect_warehouse, export_partitioned_parquet
from .ddl import TABLE_NAMES, VIEW_NAMES
from .ingest import ingest_normalized_event
from .normalize import load_model_slot_index, normalize_event
from .paths import (
    catalogs_write_guard,
    resolve_analytics_db_path,
    resolve_parquet_out_path,
    resolve_trajectory_input_path,
)
from .trial_class import load_excluded_trace_windows


def _read_jsonl(source: Path) -> tuple[list[Mapping[str, Any]], int]:
    records: list[Mapping[str, Any]] = []
    malformed = 0
    for raw in source.read_text(encoding="utf-8").splitlines():
        if not (line := raw.strip()):
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if isinstance(parsed, Mapping):
            records.append(parsed)
        else:
            malformed += 1
    return records, malformed


def _count_table(conn: Any, table: str) -> int:
    row = conn.fetchone(f"SELECT COUNT(*) FROM {table}")
    return int(row[0]) if row is not None else 0


def project_eval_analytics(
    *,
    trajectory_input: Path | str | None = None,
    analytics_db: Path | str | None = None,
    parquet_out: Path | str | None = None,
    catalogs_dir: Path | None = None,
) -> dict[str, Any]:
    """Ingest redacted eval traces into the warehouse and refresh tables and views."""
    source = resolve_trajectory_input_path(trajectory_input)
    db_path = resolve_analytics_db_path(analytics_db, catalogs_dir=catalogs_dir)
    parquet_dir = resolve_parquet_out_path(parquet_out, catalogs_dir=catalogs_dir)
    catalogs_write_guard(source, catalogs_dir=catalogs_dir)
    if not source.is_file():
        raise FileNotFoundError(f"trajectory input path not found: {source}")
    records, malformed = _read_jsonl(source)
    slot_index = load_model_slot_index(catalogs_dir=catalogs_dir)
    excluded_windows = load_excluded_trace_windows(catalogs_dir=catalogs_dir)
    conn = connect_warehouse(db_path)
    ingested = 0
    deduplicated = 0
    rejected = 0
    backend = conn.backend
    try:
        apply_schema(conn)
        for record in records:
            try:
                outcome = ingest_normalized_event(
                    conn,
                    normalize_event(
                        record,
                        model_slot_index=slot_index,
                        excluded_trace_windows=excluded_windows,
                    ),
                )
            except (TypeError, ValueError, KeyError):
                rejected += 1
                continue
            if outcome == "deduplicated":
                deduplicated += 1
            else:
                ingested += 1
        apply_schema(conn)
        exported = export_partitioned_parquet(conn, parquet_dir) if parquet_dir else []
        table_counts = {name: _count_table(conn, name) for name in TABLE_NAMES}
        backend = conn.backend
        conn.commit()
    finally:
        conn.close()
    report: dict[str, Any] = {
        "status": "ok",
        "mode": "eval_analytics_projection",
        "backend": backend,
        "trajectory_input": str(source),
        "analytics_db": str(db_path),
        "rows_read": len(records),
        "rows_ingested": ingested,
        "rows_deduplicated": deduplicated,
        "rows_rejected": rejected,
        "malformed_lines": malformed,
        "tables_refreshed": list(TABLE_NAMES),
        "views_refreshed": list(VIEW_NAMES),
        "table_counts": table_counts,
        "parquet_exported": exported,
        "catalogs_mutated": False,
    }
    return dict(redact_payload_values(report, redact_pii=True))
