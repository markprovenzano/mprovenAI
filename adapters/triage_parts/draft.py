"""Stage-2 curator draft, critic audit, and ingest validation."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.ingest_parts.pipeline import ingest_candidate_batch

from .items import IntakeItem
from .json_text import extract_json_object
from .prompts import audit_prompt, draft_prompt, repair_prompt

CompleteFn = Callable[[str, str, str], str]


def schema_findings(report: Mapping[str, Any]) -> list[str]:
    """Collect schema-shaped rejection reasons from an ingest report."""
    rows = report.get("rejected_entries")
    if not isinstance(rows, list):
        return []
    findings: list[str] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        reasons = row.get("reasons")
        if not isinstance(reasons, list):
            continue
        for reason in reasons:
            text = str(reason)
            lowered = text.lower()
            if "duplicate" in lowered or "similar" in lowered:
                continue
            findings.append(text)
    return findings


def _request_json(
    complete: CompleteFn, slot_id: str, prompt: str, stage: str
) -> dict[str, Any] | None:
    """Invoke one slot and parse a JSON object."""
    if not slot_id:
        return None
    return extract_json_object(complete(slot_id, prompt, stage))


def audit_batch(complete: CompleteFn, checker_id: str, batch: Mapping[str, Any]) -> tuple[str, str]:
    """Return ``(verdict, summary)`` from an independent checker slot."""
    parsed = _request_json(complete, checker_id, audit_prompt(batch), "check")
    if parsed is None:
        return "unparsed", "The checker response stayed outside verdict JSON."
    verdict = str(parsed.get("verdict") or "").strip().lower() or "unparsed"
    summary = str(parsed.get("plain_english_summary") or "").strip()
    return verdict, summary or "Checker completed the review."


def stage_catalog_batch(
    items: Sequence[IntakeItem],
    slots: Sequence[str],
    complete: CompleteFn,
    workspace: Path,
    id_excerpt: str,
) -> dict[str, Any]:
    """Draft, audit, validate, and repair one planned batch for catalog winners."""
    drafter = slots[0] if slots else ""
    checker = slots[1] if len(slots) > 1 and slots[1] != drafter else ""
    if not drafter:
        return _held("Routing found zero healthy slots for catalog drafting.")
    batch = _request_json(complete, drafter, draft_prompt(items, id_excerpt), "draft")
    if batch is None:
        return _held("The curator response stayed outside JSON.")
    verdict, checker_summary = ("skipped", "")
    if checker:
        verdict, checker_summary = audit_batch(complete, checker, batch)
    report = _validate(batch, workspace)
    findings = schema_findings(report)
    if findings:
        repaired = _request_json(complete, drafter, repair_prompt(batch, findings), "repair")
        if repaired is not None:
            batch = repaired
            report = _validate(batch, workspace)
    validated = report.get("status") == "validated"
    return {
        "staged": validated,
        "status": "staged" if validated else "held",
        "batch": batch if validated else None,
        "checker_verdict": verdict,
        "checker_summary": checker_summary,
        "ingest_status": report.get("status", ""),
        "ingest_summary": report.get("summary", ""),
        "summary": str(report.get("summary") or ""),
    }


def _validate(batch: Mapping[str, Any], workspace: Path) -> dict[str, Any]:
    """Run the ingest pipeline in dry-run mode."""
    return ingest_candidate_batch(batch, workspace_root=workspace, source="manual", apply=False)


def _held(summary: str) -> dict[str, Any]:
    """Return a held catalog outcome with an empty batch."""
    return {
        "staged": False,
        "status": "held",
        "batch": None,
        "checker_verdict": "skipped",
        "checker_summary": "",
        "ingest_status": "",
        "ingest_summary": "",
        "summary": summary,
    }
