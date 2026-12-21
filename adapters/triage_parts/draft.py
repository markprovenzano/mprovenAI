"""Stage-2 curator draft, multi-reviewer cross-provider audit, and ingest validation."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.ingest_parts.pipeline import ingest_candidate_batch

from .attribution import attribute_written_cards, extract_batch_entries
from .audit_panel import audit_batch, resolve_reviewers_for_drafter, run_audit_panel
from .items import IntakeItem
from .json_text import extract_json_object
from .prompts import draft_prompt, repair_prompt

CompleteFn = Callable[[str, str, str], str]
_audit_panel = run_audit_panel
_resolve_reviewers_for_drafter = resolve_reviewers_for_drafter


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


def _missing_idea_findings(items: Sequence[IntakeItem], batch: Mapping[str, Any]) -> list[str]:
    """Flag classified ideas omitted from a drafted or repaired batch."""
    if len(extract_batch_entries(batch)) >= len(items):
        return []
    pseudo_rows = [
        {
            "title": item.title,
            "raw_text": item.raw_text,
            "item_id": item.item_id,
            "bucket": "mprovenai_catalog",
        }
        for item in items
    ]
    omitted = attribute_written_cards(pseudo_rows, batch)["omitted_titles"]
    if not omitted:
        return []
    return [
        f"Batch omitted {len(omitted)} classified idea(s) ({', '.join(omitted)}); "
        "include one planned catalog entry for every classified idea."
    ]


def stage_catalog_batch(  # noqa: PLR0913
    items: Sequence[IntakeItem],
    slots: Sequence[str],
    complete: CompleteFn,
    workspace: Path,
    excerpts: tuple[str, str],
    *,
    reviewer_slots: Sequence[Mapping[str, Any]] | None = None,
    fallback_reviewers: Sequence[Mapping[str, Any]] | None = None,
    provider_by_slot: Mapping[str, str] | None = None,
    stakes: str = "low",
    reviewer_count: int = 1,
) -> dict[str, Any]:
    """Draft, multi-reviewer audit, validate, and repair one planned batch for catalog winners."""
    if not slots:
        return _held("Routing found zero healthy slots for catalog drafting.")
    id_excerpt, schema_excerpt = excerpts
    batch, drafter, drafter_idx = _draft_from_slots(
        items, slots, complete, id_excerpt, schema_excerpt
    )
    if batch is None:
        return _held("The curator response stayed outside JSON.")
    target_count = max(1, int(reviewer_count))
    reviewers, audit_fallbacks = _resolve_reviewers_for_drafter(
        slots,
        drafter_idx,
        reviewer_slots,
        provider_by_slot,
        target_count,
        fallback_reviewers=fallback_reviewers,
    )
    drafter_prov = str((provider_by_slot or {}).get(drafter) or "unknown")
    audit = _audit_panel(
        complete,
        reviewers,
        batch,
        fallback_reviewers=audit_fallbacks,
        drafter_slot_id=drafter,
        drafter_provider=drafter_prov,
        target_count=target_count,
    )
    drafter_info = {"slot_id": drafter, "provider": drafter_prov}
    if audit["verdict"] == "blocked":
        return _finish(
            batch,
            audit,
            None,
            "The checker held this batch for a later pass.",
            drafter_info=drafter_info,
            stakes=stakes,
        )
    report = _validate(batch, workspace)
    batch, report, audit = _repair_when_needed(
        items,
        batch,
        report,
        audit,
        complete,
        drafter,
        reviewers,
        schema_excerpt,
        workspace,
        fallback_reviewers=audit_fallbacks,
        drafter_provider=drafter_prov,
        target_count=target_count,
    )
    return _finish(batch, audit, report, "", drafter_info=drafter_info, stakes=stakes)


def _draft_from_slots(
    items: Sequence[IntakeItem],
    slots: Sequence[str],
    complete: CompleteFn,
    id_excerpt: str,
    schema_excerpt: str,
) -> tuple[dict[str, Any] | None, str, int]:
    """Walk ranked slots until one returns a JSON batch."""
    prompt = draft_prompt(items, id_excerpt, schema_excerpt)
    for index, slot_id in enumerate(slots):
        batch = _request_json(complete, slot_id, prompt, "draft")
        if batch is not None:
            return batch, slot_id, index
    return None, "", 0


def _repair_when_needed(  # noqa: PLR0913, PLR0917
    items: Sequence[IntakeItem],
    batch: dict[str, Any],
    report: dict[str, Any],
    audit: dict[str, Any],
    complete: CompleteFn,
    drafter: str,
    reviewers: Sequence[Mapping[str, Any]],
    schema_excerpt: str,
    workspace: Path,
    *,
    fallback_reviewers: Sequence[Mapping[str, Any]] = (),
    drafter_provider: str = "",
    target_count: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Run one repair pass when schema findings, omitted ideas, or reviewer feedback occur."""
    findings, failing_ids = _combined_findings(items, batch, report, audit)
    if not findings:
        return batch, report, audit
    repaired = _request_json(
        complete,
        drafter,
        repair_prompt(batch, findings, schema_excerpt, failing_entry_ids=failing_ids),
        "repair",
    )
    if repaired is None:
        return batch, report, audit
    report = _validate(repaired, workspace)
    if reviewers or fallback_reviewers:
        audit = _audit_panel(
            complete,
            reviewers,
            repaired,
            fallback_reviewers=fallback_reviewers,
            drafter_slot_id=drafter,
            drafter_provider=drafter_provider,
            target_count=target_count,
        )
    return repaired, report, audit


def _combined_findings(
    items: Sequence[IntakeItem],
    batch: Mapping[str, Any],
    report: Mapping[str, Any],
    audit: Mapping[str, Any],
) -> tuple[list[str], list[str]]:
    """Merge schema findings, omitted ideas, and exact failed checklist findings with entry IDs."""
    findings = schema_findings(report)
    findings.extend(_missing_idea_findings(items, batch))
    failing_ids: list[str] = []
    for row in report.get("rejected_entries") or ():
        if isinstance(row, Mapping):
            eid = str(row.get("entry_id") or "").strip()
            if eid and eid not in failing_ids:
                failing_ids.append(eid)
    checklist_findings = audit.get("checklist_findings")
    if isinstance(checklist_findings, Sequence) and not isinstance(checklist_findings, str | bytes):
        findings.extend(str(item) for item in checklist_findings if str(item).strip())
    elif audit.get("verdict") == "changes_requested":
        findings.append(str(audit.get("summary") or "The checker asked for another schema pass."))
    for eid in audit.get("failing_entry_ids") or ():
        clean = str(eid).strip()
        if clean and clean not in failing_ids:
            failing_ids.append(clean)
    return list(dict.fromkeys(findings)), failing_ids


def _finish(  # noqa: PLR0913
    batch: Mapping[str, Any],
    audit: Mapping[str, Any],
    report: Mapping[str, Any] | None,
    held_summary: str,
    *,
    drafter_info: Mapping[str, Any],
    stakes: str,
) -> dict[str, Any]:
    """Stage the batch only when schema validation and all reviewers approve it."""
    verdict = str(audit.get("verdict") or "skipped")
    checker_summary = str(audit.get("summary") or "")
    validated = isinstance(report, Mapping) and report.get("status") == "validated"
    approved = validated and verdict == "approved" and not bool(audit.get("disagreement_detected"))
    summary = str(report.get("summary") or "") if isinstance(report, Mapping) else ""
    ingest_status = str(report.get("status") or "") if isinstance(report, Mapping) else ""
    participants = {
        "drafter": dict(drafter_info),
        "reviewers": list(audit.get("reviewers") or ()),
        "stakes": stakes,
        "disagreement_detected": bool(audit.get("disagreement_detected")),
    }
    return {
        "staged": approved,
        "status": "staged" if approved else "held",
        "batch": dict(batch) if approved else None,
        "checker_verdict": verdict,
        "checker_summary": checker_summary,
        "ingest_status": ingest_status,
        "ingest_summary": summary,
        "participants": participants,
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
        "participants": None,
        "summary": summary,
    }


__all__ = ["audit_batch", "schema_findings", "stage_catalog_batch"]
