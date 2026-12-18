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
    excerpts: tuple[str, str],
) -> dict[str, Any]:
    """Draft, audit, validate, and repair one planned batch for catalog winners."""
    if not slots:
        return _held("Routing found zero healthy slots for catalog drafting.")
    id_excerpt, schema_excerpt = excerpts
    batch, drafter, checker = _draft_from_slots(items, slots, complete, id_excerpt, schema_excerpt)
    if batch is None:
        return _held("The curator response stayed outside JSON.")
    verdict, checker_summary = _initial_audit(complete, checker, batch)
    if verdict == "blocked":
        return _finish(
            batch,
            verdict,
            checker_summary,
            None,
            "The checker held this batch for a later pass.",
        )
    report = _validate(batch, workspace)
    batch, report, verdict, checker_summary = _repair_when_needed(
        batch,
        report,
        verdict,
        checker_summary,
        complete,
        drafter,
        checker,
        schema_excerpt,
        workspace,
    )
    return _finish(batch, verdict, checker_summary, report, "")


def _draft_from_slots(
    items: Sequence[IntakeItem],
    slots: Sequence[str],
    complete: CompleteFn,
    id_excerpt: str,
    schema_excerpt: str,
) -> tuple[dict[str, Any] | None, str, str]:
    """Walk ranked slots until one returns a JSON batch."""
    prompt = draft_prompt(items, id_excerpt, schema_excerpt)
    for index, slot_id in enumerate(slots):
        batch = _request_json(complete, slot_id, prompt, "draft")
        if batch is not None:
            return batch, slot_id, _distinct_checker(slots, index)
    return None, "", ""


def _distinct_checker(slots: Sequence[str], drafter_index: int) -> str:
    """Return a checker slot distinct from the drafter that produced the batch."""
    drafter = slots[drafter_index]
    for slot_id in slots[drafter_index + 1 :]:
        if slot_id != drafter:
            return slot_id
    for slot_id in slots:
        if slot_id != drafter:
            return slot_id
    return ""


def _initial_audit(complete: CompleteFn, checker: str, batch: Mapping[str, Any]) -> tuple[str, str]:
    """Audit with the checker slot when one is available."""
    if not checker:
        return "skipped", ""
    return audit_batch(complete, checker, batch)


def _repair_when_needed(  # noqa: PLR0913, PLR0917
    batch: dict[str, Any],
    report: dict[str, Any],
    verdict: str,
    checker_summary: str,
    complete: CompleteFn,
    drafter: str,
    checker: str,
    schema_excerpt: str,
    workspace: Path,
) -> tuple[dict[str, Any], dict[str, Any], str, str]:
    """Run one repair pass when schema findings or checker feedback are present."""
    findings = _combined_findings(report, verdict, checker_summary)
    if not findings:
        return batch, report, verdict, checker_summary
    repaired = _request_json(
        complete,
        drafter,
        repair_prompt(batch, findings, schema_excerpt),
        "repair",
    )
    if repaired is None:
        return batch, report, verdict, checker_summary
    report = _validate(repaired, workspace)
    if checker:
        verdict, checker_summary = audit_batch(complete, checker, repaired)
    return repaired, report, verdict, checker_summary


def _combined_findings(report: Mapping[str, Any], verdict: str, checker_summary: str) -> list[str]:
    """Merge schema findings with one checker revision request."""
    findings = schema_findings(report)
    if verdict == "changes_requested":
        findings.append(checker_summary or "The checker asked for another schema pass.")
    return findings


def _finish(
    batch: Mapping[str, Any],
    verdict: str,
    checker_summary: str,
    report: Mapping[str, Any] | None,
    held_summary: str,
) -> dict[str, Any]:
    """Stage the batch only when schema validation and the checker both approve it."""
    validated = isinstance(report, Mapping) and report.get("status") == "validated"
    approved = validated and verdict == "approved"
    summary = ""
    ingest_status = ""
    ingest_summary = ""
    if isinstance(report, Mapping):
        summary = str(report.get("summary") or "")
        ingest_status = str(report.get("status") or "")
        ingest_summary = summary
    return {
        "staged": approved,
        "status": "staged" if approved else "held",
        "batch": dict(batch) if approved else None,
        "checker_verdict": verdict,
        "checker_summary": checker_summary,
        "ingest_status": ingest_status,
        "ingest_summary": ingest_summary,
        "summary": summary or held_summary,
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
