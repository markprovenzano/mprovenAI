"""Reviewer verdict aggregation and compact participant visibility formatting."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


def _resolve_aggregate_outcome(distinct: set[str]) -> tuple[str, str]:
    """Map the set of reviewer verdicts to ``(verdict, agreement_status)``."""
    if "blocked" in distinct:
        return "blocked", "blocked"
    if distinct - {"approved", "changes_requested"}:
        return "unparsed", "blocked"
    if "changes_requested" in distinct:
        return "changes_requested", "disagreement_flagged"
    return "approved", "agreed"


def aggregate_reviewer_verdicts(reviews: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate one or more reviewer outcomes and surface cross-reviewer disagreement."""
    normalized = [
        {
            "slot_id": str(item.get("slot_id") or "unknown").strip() or "unknown",
            "provider": str(item.get("provider") or "unknown").strip() or "unknown",
            "verdict": str(item.get("verdict") or "unparsed").strip().lower() or "unparsed",
            "summary": str(item.get("summary") or "").strip(),
        }
        for item in reviews
        if isinstance(item, Mapping)
    ]
    if not normalized:
        return {
            "verdict": "skipped",
            "agreement_status": "blocked",
            "disagreement_detected": False,
            "summary": "Zero reviewers executed.",
            "reviewers": [],
        }
    distinct = {row["verdict"] for row in normalized}
    disagreement = len(distinct) > 1
    agg_verdict, agg_agreement = _resolve_aggregate_outcome(distinct)
    if disagreement:
        tally = ", ".join(f"{r['slot_id']} ({r['provider']}: {r['verdict']})" for r in normalized)
        summary = f"Reviewer disagreement surfaced across {len(normalized)} reviewers: {tally}."
    else:
        summary = (
            normalized[0]["summary"] or f"All {len(normalized)} reviewer(s) returned {agg_verdict}."
        )
    return {
        "verdict": agg_verdict,
        "agreement_status": agg_agreement,
        "disagreement_detected": disagreement,
        "summary": summary,
        "reviewers": normalized,
    }


def format_participants_lines(participants: Mapping[str, Any] | None) -> list[str]:
    """Render compact CLI lines showing Drafter and Reviewers (slot + provider + verdict)."""
    if not isinstance(participants, Mapping):
        return []
    lines: list[str] = []
    drafter = participants.get("drafter")
    if isinstance(drafter, Mapping) and (slot := str(drafter.get("slot_id") or "").strip()):
        lines.append(f"Drafter: {slot} ({str(drafter.get('provider') or 'unknown').strip()})")
    raw_reviewers = participants.get("reviewers")
    if isinstance(raw_reviewers, Sequence) and not isinstance(raw_reviewers, str | bytes):
        items = [
            f"{str(r.get('slot_id') or 'unknown').strip()} "
            f"({str(r.get('provider') or 'unknown').strip()}: "
            f"{str(r.get('verdict') or 'skipped').strip()})"
            for r in raw_reviewers
            if isinstance(r, Mapping) and str(r.get("slot_id") or "").strip()
        ]
        if items:
            lines.append(f"Reviewers: {', '.join(items)}")
    if participants.get("disagreement_detected"):
        lines.append("Reviewer disagreement: flagged across participating reviewers")
    return lines


def format_participants_markdown(participants: Mapping[str, Any] | None) -> list[str]:
    """Render a concise pull-request review panel section naming Drafter and Reviewers."""
    plain = format_participants_lines(participants)
    return ["", "## Review Panel", "", *(f"- {line}" for line in plain)] if plain else []


__all__ = [
    "aggregate_reviewer_verdicts",
    "format_participants_lines",
    "format_participants_markdown",
]
