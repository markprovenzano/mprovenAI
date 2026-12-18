"""Plain-English triage summary table."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def format_triage_summary(report: Mapping[str, Any]) -> str:
    """Render a compact stdout card for one triage run."""
    lines = [
        "=== mprovenAI Idea Triage ===",
        f"Status: {report.get('status', 'completed')}",
        f"Run: {report.get('run_id', '')}",
        f"Processed: {report.get('processed_count', 0)}",
        f"Staged: {report.get('staged_path') or 'none'}",
    ]
    publish_status = str(report.get("publish_status") or "").strip()
    if publish_status:
        lines.append(f"Publish: {publish_status}")
    pr_url = str(report.get("pr_url") or "").strip()
    if pr_url:
        lines.append(f"Pull request: {pr_url}")
    lines.append(f"{'item':<12} {'bucket':<20} {'status':<10} rationale")
    rows = report.get("rows")
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, Mapping):
                lines.append(_row_line(row))
    summary = str(report.get("summary") or "").strip()
    if summary:
        lines.append(summary)
    return "\n".join(lines)


def _row_line(row: Mapping[str, Any]) -> str:
    """Format one summary row."""
    return (
        f"{str(row.get('item_id', ''))[:12]:<12} "
        f"{str(row.get('bucket', '')):<20} "
        f"{str(row.get('status', '')):<10} "
        f"{row.get('rationale', '')}"
    )
