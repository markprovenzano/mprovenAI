"""Offline ``eval_sweep --project-analytics`` CLI helpers."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .project import project_eval_analytics


def add_analytics_projection_args(parser: Any) -> None:
    """Register analytics warehouse projection flags on an ``eval_sweep`` parser."""
    parser.add_argument(
        "--project-analytics",
        action="store_true",
        help="Project eval traces into the derived analytics warehouse offline.",
    )
    parser.add_argument(
        "--analytics-db",
        default=None,
        help="Optional warehouse path outside catalogs/ (defaults to ledger/analytics/).",
    )
    parser.add_argument(
        "--parquet-out",
        default=None,
        help="Optional Parquet export directory used when the DuckDB backend is active.",
    )


def format_analytics_projection_summary(report: Mapping[str, Any]) -> str:
    """Render a compact redacted summary card for analytics warehouse projection."""
    tables = report.get("tables_refreshed") or ()
    views = report.get("views_refreshed") or ()
    lines = [
        "=== mprovenAI Eval Analytics Projection ===",
        (
            f"Rows ingested: {int(report.get('rows_ingested') or 0)} | "
            f"Deduplicated: {int(report.get('rows_deduplicated') or 0)} | "
            f"Read: {int(report.get('rows_read') or 0)}"
        ),
        f"Tables refreshed: {len(tables)} | Views refreshed: {len(views)}",
        f"Warehouse: {report.get('analytics_db')}",
        "Catalogs mutated: False",
    ]
    return "\n".join(lines)


def handle_analytics_projection_cli(args: Any, *, catalogs_dir: Path | None = None) -> int:
    """Execute ``--project-analytics`` and print JSON or the compact summary card."""
    report = project_eval_analytics(
        trajectory_input=getattr(args, "trajectory_input", None),
        analytics_db=getattr(args, "analytics_db", None),
        parquet_out=getattr(args, "parquet_out", None),
        catalogs_dir=catalogs_dir,
    )
    if getattr(args, "json_output", False):
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_analytics_projection_summary(report))
    return 0 if report.get("status") == "ok" else 1
