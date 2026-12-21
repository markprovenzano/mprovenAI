"""Stage-2 curator draft, multi-reviewer cross-provider audit, and ingest validation."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.ingest_parts.pipeline import ingest_candidate_batch
from adapters.model_check_parts.reviewer_routing import aggregate_reviewer_verdicts

from .attribution import attribute_written_cards, extract_batch_entries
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


def _audit_panel(
    complete: CompleteFn,
    reviewers: Sequence[Mapping[str, Any]],
    batch: Mapping[str, Any],
) -> dict[str, Any]:
    """Run audit across all selected cross-provider reviewers and aggregate verdicts."""
    if not reviewers:
        return {
            "verdict": "skipped",
            "agreement_status": "blocked",
            "disagreement_detected": False,
            "summary": "",
            "reviewers": [],
        }
    outcomes: list[dict[str, Any]] = []
    for rev in reviewers:
        slot_id = str(rev.get("slot_id") or "").strip()
        if not slot_id:
            continue
        verdict, summary = audit_batch(complete, slot_id, batch)
        outcomes.append(
            {
                "slot_id": slot_id,
                "provider": str(rev.get("provider") or "unknown").strip() or "unknown",
                "verdict": verdict,
                "summary": summary,
            }
        )
    return aggregate_reviewer_verdicts(outcomes)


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


def _resolve_reviewers_for_drafter(
    slots: Sequence[str],
    drafter_index: int,
    reviewer_slots: Sequence[Mapping[str, Any]] | None,
    provider_by_slot: Mapping[str, str] | None,
    reviewer_count: int,
) -> list[dict[str, Any]]:
    """Build ordered reviewer list distinct from the actual drafter slot and provider."""
    drafter = slots[drafter_index]
    prov_map = provider_by_slot or {}
    drafter_prov = str(prov_map.get(drafter) or "").strip().lower()
    picked: list[dict[str, Any]] = []
    seen_slots: set[str] = {drafter}
    seen_provs: set[str] = {drafter_prov} if drafter_prov else set()

    def _try_add(slot_id: str, prov: str, *, require_new_prov: bool) -> None:
        if not slot_id or slot_id in seen_slots or len(picked) >= reviewer_count:
            return
        clean_prov = prov.strip().lower() or "unknown"
        if require_new_prov and clean_prov != "unknown" and clean_prov in seen_provs:
            return
        picked.append({"slot_id": slot_id, "provider": clean_prov})
        seen_slots.add(slot_id)
        if clean_prov != "unknown":
            seen_provs.add(clean_prov)

    for rev in reviewer_slots or ():
        sid = str(rev.get("slot_id") or "").strip()
        prov = str(rev.get("provider") or prov_map.get(sid) or "unknown")
        _try_add(sid, prov, require_new_prov=True)
    ordered_fallback = [*slots[drafter_index + 1 :], *slots[:drafter_index]]
    for require_new_prov in (True, False):
        for sid in ordered_fallback:
            _try_add(sid, prov_map.get(sid, "unknown"), require_new_prov=require_new_prov)
    return picked


def stage_catalog_batch(  # noqa: PLR0913
    items: Sequence[IntakeItem],
    slots: Sequence[str],
    complete: CompleteFn,
    workspace: Path,
    excerpts: tuple[str, str],
    *,
    reviewer_slots: Sequence[Mapping[str, Any]] | None = None,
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
    reviewers = _resolve_reviewers_for_drafter(
        slots, drafter_idx, reviewer_slots, provider_by_slot, max(1, int(reviewer_count))
    )
    audit = _audit_panel(complete, reviewers, batch)
    drafter_info = {
        "slot_id": drafter,
        "provider": str((provider_by_slot or {}).get(drafter) or "unknown"),
    }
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
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Run one repair pass when schema findings, omitted ideas, or reviewer feedback occur."""
    findings = _combined_findings(items, batch, report, audit)
    if not findings:
        return batch, report, audit
    repaired = _request_json(
        complete,
        drafter,
        repair_prompt(batch, findings, schema_excerpt),
        "repair",
    )
    if repaired is None:
        return batch, report, audit
    report = _validate(repaired, workspace)
    if reviewers:
        audit = _audit_panel(complete, reviewers, repaired)
    return repaired, report, audit


def _combined_findings(
    items: Sequence[IntakeItem],
    batch: Mapping[str, Any],
    report: Mapping[str, Any],
    audit: Mapping[str, Any],
) -> list[str]:
    """Merge schema findings, omitted idea checks, and reviewer revision requests."""
    findings = schema_findings(report)
    findings.extend(_missing_idea_findings(items, batch))
    if audit.get("verdict") == "changes_requested":
        findings.append(str(audit.get("summary") or "The checker asked for another schema pass."))
    return findings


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
