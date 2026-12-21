"""Cross-provider reviewer audit panel with clean distinct-provider failover."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from adapters.model_check_parts.reviewer_routing import aggregate_reviewer_verdicts

from .json_text import extract_json_object
from .micro_reviewers import (
    ADVERSARIAL_DEFECT_SPECIALIST,
    build_specialist_audit_prompt,
    parse_specialist_verdict,
    select_micro_reviewer_specialists,
)

CompleteFn = Callable[[str, str, str], str]

_VALID_REVIEWER_VERDICTS = frozenset({"approved", "changes_requested", "blocked"})
_REVIEWER_TRANSPORT_ERRORS = (
    RuntimeError,
    OSError,
    TimeoutError,
    ValueError,
    KeyError,
    PermissionError,
)


def audit_batch_specialist(
    complete: CompleteFn,
    checker_id: str,
    batch: Mapping[str, Any],
    *,
    specialist: Mapping[str, Any] | None = None,
    skills_catalog: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run one checklist-driven specialist micro-reviewer pass with fail-closed evidence checks."""
    active_spec = specialist or ADVERSARIAL_DEFECT_SPECIALIST
    sid = str(active_spec.get("specialist_id") or "adversarial_defect_hunter")
    if not checker_id:
        return parse_specialist_verdict(None, active_spec)
    prompt = build_specialist_audit_prompt(batch, active_spec, skills_catalog=skills_catalog)
    try:
        parsed = extract_json_object(complete(checker_id, prompt, "check"))
    except _REVIEWER_TRANSPORT_ERRORS:
        return {
            "specialist_id": sid,
            "verdict": "unparsed",
            "summary": "The checker slot encountered a transport or credential error.",
            "checklist_evidence": [],
            "findings": [],
            "failing_entry_ids": [],
            "bare_approval_rejected": False,
        }
    return parse_specialist_verdict(parsed, active_spec)


def audit_batch(
    complete: CompleteFn,
    checker_id: str,
    batch: Mapping[str, Any],
    *,
    specialist: Mapping[str, Any] | None = None,
    skills_catalog: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    """Return ``(verdict, summary)`` from an independent checklist-backed checker slot."""
    outcome = audit_batch_specialist(
        complete, checker_id, batch, specialist=specialist, skills_catalog=skills_catalog
    )
    return str(outcome["verdict"]), str(outcome["summary"])


def _ordered_audit_candidates(
    reviewers: Sequence[Mapping[str, Any]],
    fallback_reviewers: Sequence[Mapping[str, Any]],
    drafter_slot_id: str,
) -> list[dict[str, str]]:
    """Deduplicate primary and fallback reviewers while keeping the drafter excluded."""
    seen: set[str] = {drafter_slot_id} if drafter_slot_id else set()
    ordered: list[dict[str, str]] = []
    for entry in (*reviewers, *fallback_reviewers):
        if not isinstance(entry, Mapping):
            continue
        slot_id = str(entry.get("slot_id") or "").strip()
        if not slot_id or slot_id in seen:
            continue
        seen.add(slot_id)
        prov = str(entry.get("provider") or "unknown").strip().lower() or "unknown"
        ordered.append({"slot_id": slot_id, "provider": prov})
    return ordered


def _run_audit_pass(
    complete: CompleteFn,
    candidates: Sequence[Mapping[str, str]],
    batch: Mapping[str, Any],
    state: dict[str, Any],
    *,
    require_distinct_prov: bool,
) -> None:
    """Attempt unused candidates for one diversity pass until ``needed`` valid verdicts arrive."""
    specialists = state["specialists"]
    skills_catalog = state.get("skills_catalog")
    for cand in candidates:
        if len(state["outcomes"]) >= state["needed"]:
            return
        sid, prov = cand["slot_id"], cand["provider"]
        if sid in state["tried"]:
            continue
        if require_distinct_prov and prov != "unknown" and prov in state["used_provs"]:
            continue
        state["tried"].add(sid)
        spec = specialists[len(state["outcomes"]) % len(specialists)]
        parsed = audit_batch_specialist(
            complete, sid, batch, specialist=spec, skills_catalog=skills_catalog
        )
        verdict = str(parsed["verdict"])
        row = {
            "slot_id": sid,
            "provider": prov,
            "specialist_id": str(parsed["specialist_id"]),
            "verdict": verdict,
            "summary": str(parsed["summary"]),
            "checklist_evidence": list(parsed["checklist_evidence"]),
            "findings": list(parsed["findings"]),
            "failing_entry_ids": list(parsed["failing_entry_ids"]),
            "bare_approval_rejected": bool(parsed["bare_approval_rejected"]),
        }
        if verdict in _VALID_REVIEWER_VERDICTS:
            state["outcomes"].append(row)
            if prov != "unknown":
                state["used_provs"].add(prov)
        else:
            state["failed"].append(row)


def _collect_panel_findings(rows: Sequence[Mapping[str, Any]]) -> tuple[list[str], list[str]]:
    findings: list[str] = []
    failing_ids: list[str] = []
    for row in rows:
        findings.extend(str(f) for f in row.get("findings", ()) if str(f).strip())
        failing_ids.extend(str(e) for e in row.get("failing_entry_ids", ()) if str(e).strip())
    return list(dict.fromkeys(findings)), list(dict.fromkeys(failing_ids))


def run_audit_panel(  # noqa: PLR0913
    complete: CompleteFn,
    reviewers: Sequence[Mapping[str, Any]],
    batch: Mapping[str, Any],
    *,
    fallback_reviewers: Sequence[Mapping[str, Any]] = (),
    drafter_slot_id: str = "",
    drafter_provider: str = "",
    target_count: int | None = None,
    skills_catalog: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run specialized micro-reviewers across cross-provider slots with clean failover."""
    candidates = _ordered_audit_candidates(reviewers, fallback_reviewers, drafter_slot_id.strip())
    if not candidates:
        return {
            "verdict": "skipped",
            "agreement_status": "blocked",
            "disagreement_detected": False,
            "summary": "",
            "reviewers": [],
            "checklist_findings": [],
            "failing_entry_ids": [],
        }
    needed = max(1, int(target_count)) if target_count is not None else max(1, len(reviewers))
    clean_dprov = drafter_provider.strip().lower()
    used_provs: set[str] = {clean_dprov} if clean_dprov and clean_dprov != "unknown" else set()
    state: dict[str, Any] = {
        "needed": needed,
        "specialists": select_micro_reviewer_specialists(needed),
        "skills_catalog": skills_catalog,
        "used_provs": used_provs,
        "tried": set(),
        "outcomes": [],
        "failed": [],
    }
    for require_distinct in (True, False):
        _run_audit_pass(complete, candidates, batch, state, require_distinct_prov=require_distinct)
    final_rows = list(state["outcomes"])
    if len(final_rows) < state["needed"] and state["failed"]:
        final_rows.append(state["failed"][-1])
    aggregated = aggregate_reviewer_verdicts(final_rows)
    aggregated["reviewers"] = final_rows
    findings, failing_ids = _collect_panel_findings(final_rows)
    aggregated["checklist_findings"] = findings
    aggregated["failing_entry_ids"] = failing_ids
    if state["failed"]:
        aggregated["failed_reviewers"] = list(state["failed"])
    return aggregated


def _collect_ordered_candidates(
    slots: Sequence[str],
    drafter_index: int,
    reviewer_slots: Sequence[Mapping[str, Any]] | None,
    fallback_reviewers: Sequence[Mapping[str, Any]] | None,
    prov_map: Mapping[str, str],
) -> list[dict[str, str]]:
    """Build deduplicated reviewer candidates excluding the active drafter."""
    drafter = slots[drafter_index]
    seen: set[str] = {drafter}
    ordered: list[dict[str, str]] = []
    for rev in (*(reviewer_slots or ()), *(fallback_reviewers or ())):
        if isinstance(rev, Mapping):
            sid = str(rev.get("slot_id") or "").strip()
            if sid and sid not in seen:
                seen.add(sid)
                prov = str(rev.get("provider") or prov_map.get(sid) or "unknown").strip().lower()
                ordered.append({"slot_id": sid, "provider": prov or "unknown"})
    for sid in (*slots[drafter_index + 1 :], *slots[:drafter_index]):
        if sid and sid not in seen:
            seen.add(sid)
            prov = str(prov_map.get(sid, "unknown")).strip().lower() or "unknown"
            ordered.append({"slot_id": sid, "provider": prov})
    return ordered


def resolve_reviewers_for_drafter(  # noqa: PLR0913
    slots: Sequence[str],
    drafter_index: int,
    reviewer_slots: Sequence[Mapping[str, Any]] | None,
    provider_by_slot: Mapping[str, str] | None,
    reviewer_count: int,
    *,
    fallback_reviewers: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build primary reviewer list and ordered failover candidates distinct from the drafter."""
    prov_map = provider_by_slot or {}
    drafter_prov = str(prov_map.get(slots[drafter_index]) or "").strip().lower()
    ordered = _collect_ordered_candidates(
        slots, drafter_index, reviewer_slots, fallback_reviewers, prov_map
    )
    picked: list[dict[str, Any]] = []
    picked_slots: set[str] = set()
    seen_provs: set[str] = {drafter_prov} if drafter_prov and drafter_prov != "unknown" else set()
    for require_new_prov in (True, False):
        for cand in ordered:
            if len(picked) >= reviewer_count:
                break
            sid, prov = cand["slot_id"], cand["provider"]
            if sid in picked_slots or (
                require_new_prov and prov != "unknown" and prov in seen_provs
            ):
                continue
            picked.append(cand)
            picked_slots.add(sid)
            if prov != "unknown":
                seen_provs.add(prov)
    return picked, [c for c in ordered if c["slot_id"] not in picked_slots]
