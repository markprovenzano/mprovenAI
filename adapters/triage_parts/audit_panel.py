"""Cross-provider reviewer audit panel with clean distinct-provider failover."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from adapters.model_check_parts.reviewer_routing import aggregate_reviewer_verdicts

from .json_text import extract_json_object
from .prompts import audit_prompt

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


def audit_batch(complete: CompleteFn, checker_id: str, batch: Mapping[str, Any]) -> tuple[str, str]:
    """Return ``(verdict, summary)`` from an independent checker slot."""
    if not checker_id:
        return "unparsed", "The checker response stayed outside verdict JSON."
    try:
        parsed = extract_json_object(complete(checker_id, audit_prompt(batch), "check"))
    except _REVIEWER_TRANSPORT_ERRORS:
        return "unparsed", "The checker slot encountered a transport or credential error."
    if parsed is None:
        return "unparsed", "The checker response stayed outside verdict JSON."
    verdict = str(parsed.get("verdict") or "").strip().lower() or "unparsed"
    summary = str(parsed.get("plain_english_summary") or "").strip()
    return verdict, summary or "Checker completed the review."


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
    for cand in candidates:
        if len(state["outcomes"]) >= state["needed"]:
            return
        sid, prov = cand["slot_id"], cand["provider"]
        if sid in state["tried"]:
            continue
        if require_distinct_prov and prov != "unknown" and prov in state["used_provs"]:
            continue
        state["tried"].add(sid)
        verdict, summary = audit_batch(complete, sid, batch)
        row = {"slot_id": sid, "provider": prov, "verdict": verdict, "summary": summary}
        if verdict in _VALID_REVIEWER_VERDICTS:
            state["outcomes"].append(row)
            if prov != "unknown":
                state["used_provs"].add(prov)
        else:
            state["failed"].append(row)


def run_audit_panel(  # noqa: PLR0913
    complete: CompleteFn,
    reviewers: Sequence[Mapping[str, Any]],
    batch: Mapping[str, Any],
    *,
    fallback_reviewers: Sequence[Mapping[str, Any]] = (),
    drafter_slot_id: str = "",
    drafter_provider: str = "",
    target_count: int | None = None,
) -> dict[str, Any]:
    """Run audit across cross-provider reviewers, failing over cleanly on transport/unparsed."""
    candidates = _ordered_audit_candidates(reviewers, fallback_reviewers, drafter_slot_id.strip())
    if not candidates:
        return {
            "verdict": "skipped",
            "agreement_status": "blocked",
            "disagreement_detected": False,
            "summary": "",
            "reviewers": [],
        }
    clean_dprov = drafter_provider.strip().lower()
    used_provs: set[str] = {clean_dprov} if clean_dprov and clean_dprov != "unknown" else set()
    state: dict[str, Any] = {
        "needed": max(1, int(target_count)) if target_count is not None else max(1, len(reviewers)),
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
