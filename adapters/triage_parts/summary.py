"""Plain-English triage summary table."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from adapters.model_check_parts.reviewer_routing import format_participants_lines


def _optional_publish_lines(report: Mapping[str, Any]) -> list[str]:
    lines: list[str] = []
    for key, label in (
        ("publish_status", "Publish"),
        ("failed_step", "Failed step"),
        ("publish_error_tail", "Publish error"),
        ("pr_url", "Pull request"),
        ("hopper_cleanup", "Hopper cleanup"),
    ):
        value = str(report.get(key) or "").strip()
        if value:
            lines.append(f"{label}: {value}")
    omitted = report.get("omitted_card_titles")
    if isinstance(omitted, list) and omitted:
        lines.append(f"Omitted from PR diff (kept in hopper): {', '.join(str(t) for t in omitted)}")
    return lines


def _gate_failure_lines(report: Mapping[str, Any]) -> list[str]:
    lines: list[str] = []
    gate_ids = report.get("failing_gate_ids")
    if isinstance(gate_ids, list) and gate_ids:
        lines.append(f"Failing gates: {', '.join(str(g) for g in gate_ids)}")
    gate_lines = report.get("gate_failure_lines")
    if isinstance(gate_lines, list) and gate_lines:
        lines.append("Gate errors:")
        lines.extend(f"  - {line}" for line in gate_lines)
    return lines


def format_triage_summary(report: Mapping[str, Any]) -> str:
    """Render a compact stdout card for one triage run."""
    lines = [
        "=== mprovenAI Idea Triage ===",
        f"Status: {report.get('status', 'completed')}",
        f"Run: {report.get('run_id', '')}",
        f"Processed: {report.get('processed_count', 0)}",
        f"Staged: {report.get('staged_path') or 'none'}",
        *format_participants_lines(
            report.get("participants") if isinstance(report.get("participants"), Mapping) else None
        ),
        *_optional_publish_lines(report),
        f"{'item':<12} {'bucket':<20} {'status':<10} rationale",
    ]
    rows = report.get("rows")
    if isinstance(rows, list):
        lines.extend(_row_line(row) for row in rows if isinstance(row, Mapping))
    lines.extend(_gate_failure_lines(report))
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
