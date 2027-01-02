"""Dynamic loading and affirmative rendering of skill contracts from ``catalogs/skills/``."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import load_catalog_payload

DEFAULT_SKILLS_CATALOG_PATH = Path("catalogs/skills.json")
_DEFAULT_FIELD_LIMIT = 180  # safety-invariant: compact skill contract field truncation bound
_DEFAULT_MAX_SKILLS = 4


def _clip(text: str, limit: int = _DEFAULT_FIELD_LIMIT) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    return f"{clean[: max(0, limit - 3)].rstrip()}..."


def _join_list(raw: Any, limit: int = _DEFAULT_FIELD_LIMIT) -> str:
    if isinstance(raw, str):
        return _clip(raw, limit)
    if isinstance(raw, Sequence) and not isinstance(raw, str | bytes):
        parts = [str(item).strip() for item in raw if str(item).strip()]
        return _clip("; ".join(parts), limit)
    return ""


def _read_skills_entries(
    skills_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    skills_catalog_path: Path,
) -> list[Mapping[str, Any]]:
    if isinstance(skills_catalog, Mapping):
        raw = skills_catalog.get("skills")
    elif isinstance(skills_catalog, Sequence) and not isinstance(skills_catalog, str | bytes):
        raw = list(skills_catalog)
    else:
        loaded, err = load_catalog_payload(skills_catalog_path)
        raw = loaded.get("skills") if err is None and isinstance(loaded, Mapping) else None
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [
        item
        for item in raw
        if isinstance(item, Mapping) and str(item.get("skill_id") or "").strip()
    ]


def _extract_contract(entry: Mapping[str, Any]) -> dict[str, Any]:
    raw_ctx = entry.get("context_requirements")
    raw_out = entry.get("output_contract")
    return {
        "skill_id": str(entry.get("skill_id") or "").strip(),
        "status": str(entry.get("status") or "planned").strip(),
        "is_core": bool(entry.get("is_core", False)),
        "purpose": str(entry.get("purpose") or entry.get("description") or "").strip(),
        "context_requirements": (
            [str(x).strip() for x in raw_ctx if str(x).strip()]
            if isinstance(raw_ctx, Sequence) and not isinstance(raw_ctx, str | bytes)
            else []
        ),
        "output_contract": (
            [str(x).strip() for x in raw_out if str(x).strip()]
            if isinstance(raw_out, Sequence) and not isinstance(raw_out, str | bytes)
            else []
        ),
        "exit_condition": str(entry.get("exit_condition") or "").strip(),
    }


def _matches_step_and_harness(
    entry: Mapping[str, Any], *, step: str | None, harness_id: str | None
) -> bool:
    if harness_id:
        applies = entry.get("applies_to_harnesses")
        if isinstance(applies, Sequence) and not isinstance(applies, str | bytes):
            allowed = {str(h).strip() for h in applies if str(h).strip()}
            if allowed and "all" not in allowed and harness_id not in allowed:
                return False
    if step:
        steps = entry.get("steps")
        if not isinstance(steps, Sequence) or isinstance(steps, str | bytes):
            return False
        if step not in {str(s).strip() for s in steps}:
            return False
    return True


def _select_by_ids(
    entries: Sequence[Mapping[str, Any]],
    skill_ids: Sequence[str],
    *,
    include_planned: bool,
    cap: int,
) -> list[dict[str, Any]]:
    by_id = {str(e["skill_id"]).strip(): e for e in entries}
    picked: list[dict[str, Any]] = []
    for raw_id in skill_ids:
        entry = by_id.get(str(raw_id).strip())
        if entry is None:
            continue
        if not include_planned and str(entry.get("status") or "").strip() != "active":
            continue
        picked.append(_extract_contract(entry))
        if len(picked) >= cap:
            break
    return picked


def _select_by_scope(  # noqa: PLR0913
    entries: Sequence[Mapping[str, Any]],
    *,
    step: str | None,
    harness_id: str | None,
    include_core: bool,
    include_planned: bool,
    cap: int,
) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    for entry in entries:
        if not include_planned and str(entry.get("status") or "").strip() != "active":
            continue
        is_core = bool(entry.get("is_core", False))
        if (is_core and include_core) or (
            not is_core and _matches_step_and_harness(entry, step=step, harness_id=harness_id)
        ):
            selected.append(_extract_contract(entry))
        if len(selected) >= cap:
            break
    return selected


def load_skill_contracts(  # noqa: PLR0913
    skill_ids: Sequence[str] | None = None,
    *,
    step: str | None = None,
    harness_id: str | None = None,
    include_core: bool = False,
    include_planned: bool = False,
    skills_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    skills_catalog_path: Path = DEFAULT_SKILLS_CATALOG_PATH,
    max_skills: int = _DEFAULT_MAX_SKILLS,
) -> list[dict[str, Any]]:
    """Load structured skill contracts dynamically from ``catalogs/skills/``."""
    entries = _read_skills_entries(skills_catalog, skills_catalog_path)
    if not entries:
        return []
    cap = max(1, int(max_skills))
    if skill_ids:
        return _select_by_ids(entries, skill_ids, include_planned=include_planned, cap=cap)
    return _select_by_scope(
        entries,
        step=step,
        harness_id=harness_id,
        include_core=include_core,
        include_planned=include_planned,
        cap=cap,
    )


def format_skill_contract_block(
    skill: Mapping[str, Any], *, max_field_chars: int = _DEFAULT_FIELD_LIMIT
) -> str:
    """Render one compact, affirmative skill contract block for live model prompts."""
    sid = str(skill.get("skill_id") or "").strip()
    if not sid:
        return ""
    purpose = _clip(str(skill.get("purpose") or skill.get("description") or ""), max_field_chars)
    ctx_req = _join_list(skill.get("context_requirements"), max_field_chars)
    out_contract = _join_list(skill.get("output_contract"), max_field_chars)
    exit_cond = _clip(str(skill.get("exit_condition") or ""), max_field_chars)
    lines = [f"Skill {sid}: {purpose}" if purpose else f"Skill {sid}:"]
    if ctx_req:
        lines.append(f"Context: {ctx_req}")
    if out_contract:
        lines.append(f"Output contract: {out_contract}")
    if exit_cond:
        lines.append(f"Exit: {exit_cond}")
    return "\n".join(lines)


def render_skill_contracts_section(  # noqa: PLR0913
    skill_ids: Sequence[str] | None = None,
    *,
    step: str | None = None,
    harness_id: str | None = None,
    include_core: bool = False,
    include_planned: bool = False,
    skills_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    skills_catalog_path: Path = DEFAULT_SKILLS_CATALOG_PATH,
    max_skills: int = _DEFAULT_MAX_SKILLS,
    max_field_chars: int = _DEFAULT_FIELD_LIMIT,
    header: str = "Active skill contracts:",
) -> str:
    """Load and format active/requested skill contracts into one compact prompt section."""
    contracts = load_skill_contracts(
        skill_ids,
        step=step,
        harness_id=harness_id,
        include_core=include_core,
        include_planned=include_planned,
        skills_catalog=skills_catalog,
        skills_catalog_path=skills_catalog_path,
        max_skills=max_skills,
    )
    blocks = [
        block
        for contract in contracts
        if (block := format_skill_contract_block(contract, max_field_chars=max_field_chars))
    ]
    if not blocks:
        return ""
    joined = "\n\n".join(blocks)
    return f"{header}\n{joined}" if header.strip() else joined


_DOGFOOD_DRAFT_SKILLS: tuple[str, ...] = (
    "scope-to-projected-slice",
    "one-primary-output",
    "compact-handoff",
)
_DOGFOOD_RETRY_SKILLS: tuple[str, ...] = (
    "scope-to-projected-slice",
    "strict-json-self-repair",
    "compact-handoff",
)


def resolve_dogfood_skill_block(
    ctx: Mapping[str, Any], cfg: Mapping[str, Any] | None = None
) -> str:
    """Load compact active skill contracts for one dogfood drafting or retry attempt."""
    source = cfg if isinstance(cfg, Mapping) else {}
    raw_ids = ctx.get("skill_ids") or source.get("skill_ids")
    if isinstance(raw_ids, Sequence) and not isinstance(raw_ids, str | bytes) and raw_ids:
        skill_ids: Sequence[str] = [str(s).strip() for s in raw_ids if str(s).strip()]
    else:
        skill_ids = (
            _DOGFOOD_RETRY_SKILLS if int(ctx.get("attempt") or 1) > 1 else _DOGFOOD_DRAFT_SKILLS
        )
    skills_path = source.get("skills_catalog_path")
    return render_skill_contracts_section(
        skill_ids,
        skills_catalog=source.get("skills_catalog"),
        skills_catalog_path=Path(skills_path) if skills_path else DEFAULT_SKILLS_CATALOG_PATH,
        max_skills=len(skill_ids),
    )


VALID_VERDICTS = frozenset({"approved", "changes_requested", "blocked"})

SAFETY_MUTABILITY_SPECIALIST: dict[str, Any] = {
    "specialist_id": "safety_mutability",
    "title": "Safety & Mutability Specialist",
    "skill_ids": ("surface-disagreement",),
    "include_planned_skills": False,
    "checklist_ids": (
        "mutable_uncacheable",
        "mutable_requires_confirmation",
        "reversibility_aligned",
    ),
    "focus": (
        "Inspect exclusively mutability, cacheable, requires_confirmation, and reversible "
        "invariants across every tool and entry. Confirm mutable tools set cacheable=false "
        "and requires_confirmation=true, and confirm read_only defaults match actual behavior."
    ),
}

NAMING_TAXONOMY_SPECIALIST: dict[str, Any] = {
    "specialist_id": "naming_taxonomy_contract",
    "title": "Naming, Taxonomy & Contract Specialist",
    "skill_ids": ("positive-framing", "surface-disagreement"),
    "include_planned_skills": False,
    "checklist_ids": (
        "clean_entity_id",
        "accurate_category",
        "concrete_exit_condition",
    ),
    "focus": (
        "Inspect exclusively identifier hygiene, category accuracy, and concrete contract "
        "exit conditions. Flag redundant entity-type prefixes (tool-, skill-, role-, model-), "
        "mismatched categories, and boilerplate placeholder exit_condition text."
    ),
}

ADVERSARIAL_DEFECT_SPECIALIST: dict[str, Any] = {
    "specialist_id": "adversarial_defect_hunter",
    "title": "Adversarial Defect Hunter",
    "skill_ids": ("adversarial-challenge", "surface-disagreement"),
    "include_planned_skills": True,
    "checklist_ids": (
        "mutability_safety_invariants",
        "naming_and_category_accuracy",
        "concrete_contract_fields",
    ),
    "focus": (
        "Verify safety mutability invariants, clean entity identifiers, accurate categories, "
        "and concrete contract fields strictly from the supplied batch. Compliant mutable tools "
        "set requires_confirmation=true and cacheable=false (with reversible=false valid for "
        "direct disk writes). Compliant read_only tools set reversible=true, "
        "requires_confirmation=false, cacheable=true, and mcp_server=null for cli or "
        "python_library adapters. Flag genuine contradictions (mutable with cacheable=true or "
        "requires_confirmation=false, redundant entity prefixes like tool-/skill-, mismatched "
        "category, or placeholder ellipsis exit_condition) and approve compliant drafts cleanly "
        "with empty defects."
    ),
}

MICRO_REVIEWER_SPECIALISTS: tuple[dict[str, Any], ...] = (
    SAFETY_MUTABILITY_SPECIALIST,
    NAMING_TAXONOMY_SPECIALIST,
    ADVERSARIAL_DEFECT_SPECIALIST,
)

_TWO_REVIEWER_DEPTH = 2
_EMPTY_DEFECT_MARKERS: frozenset[str] = frozenset(
    {
        "none",
        "n/a",
        "na",
        "no defects",
        "no defect",
        "zero defects",
        "none found",
        "no issues",
        "no issues found",
        "pass",
        "passed",
    }
)


def select_micro_reviewer_specialists(panel_depth: int) -> tuple[dict[str, Any], ...]:
    """Select focused specialist passes matching the configured reviewer panel depth."""
    depth = max(1, int(panel_depth))
    if depth == 1:
        return (ADVERSARIAL_DEFECT_SPECIALIST,)
    if depth == _TWO_REVIEWER_DEPTH:
        return (SAFETY_MUTABILITY_SPECIALIST, ADVERSARIAL_DEFECT_SPECIALIST)
    ordered = list(MICRO_REVIEWER_SPECIALISTS)
    while len(ordered) < depth:
        ordered.append(MICRO_REVIEWER_SPECIALISTS[len(ordered) % len(MICRO_REVIEWER_SPECIALISTS)])
    return tuple(ordered[:depth])


def build_specialist_audit_prompt(
    batch: Mapping[str, Any],
    specialist: Mapping[str, Any],
    *,
    skills_catalog: Mapping[str, Any] | None = None,
) -> str:
    """Build one tight, checklist-driven specialist micro-reviewer prompt."""
    rendered_batch = json.dumps(batch, indent=2, sort_keys=True)
    skill_ids = tuple(str(s) for s in (specialist.get("skill_ids") or ()) if str(s).strip())
    skill_block = render_skill_contracts_section(
        skill_ids,
        include_planned=bool(specialist.get("include_planned_skills", False)),
        skills_catalog=skills_catalog,
        max_skills=max(1, len(skill_ids)),
    )
    skill_section = f"{skill_block}\n" if skill_block else ""
    checks = ", ".join(str(c) for c in (specialist.get("checklist_ids") or ()))
    sid = str(specialist.get("specialist_id") or "adversarial_defect_hunter")
    title = str(specialist.get("title") or "Micro-Reviewer Specialist")
    focus = str(specialist.get("focus") or "").strip()
    return (
        f"You are the {title} ({sid}) micro-reviewer.\n"
        f"{skill_section}"
        f"Focus: {focus}\n"
        f"Required checklist checks: {checks}\n"
        "Return one strict JSON object with explicit checklist evidence:\n"
        '{"verdict":"approved"|"changes_requested"|"blocked",'
        f'"specialist_id":"{sid}",'
        '"checklist_evidence":[{"check_id":"...","status":"pass"|"fail",'
        '"entry_id":"...","evidence":"concrete observation"}],'
        '"defects":[{"entry_id":"...","check_id":"...","detail":"concrete fix needed"}],'
        '"plain_english_summary":"one sentence"}\n'
        "Treat minimal planned drafts as complete when every supplied field satisfies the "
        "checklist invariants; return verdict='approved' with defects=[] whenever all checks "
        "pass, and reserve changes_requested or blocked strictly for concrete contradictions "
        "present in the supplied batch.\n"
        "Approval requires completed checklist_evidence confirming every check passed with zero "
        "defects; bare approval requires explicit checklist_evidence.\n"
        f"Batch:\n{rendered_batch}\n"
    )


def _raw_evidence_rows(raw: Any) -> list[Any]:
    if isinstance(raw, Mapping):
        return [
            {"check_id": k, "status": "pass", "evidence": str(v)}
            for k, v in raw.items()
            if str(k).strip() and str(v).strip()
        ]
    if isinstance(raw, Sequence) and not isinstance(raw, str | bytes):
        return list(raw)
    return []


def _parse_evidence_row(item: Any) -> dict[str, str] | None:
    if not isinstance(item, Mapping):
        return None
    cid = str(item.get("check_id") or item.get("check") or "").strip()
    ev = str(item.get("evidence") or item.get("detail") or item.get("note") or "").strip()
    if not cid or not ev:
        return None
    st = str(item.get("status") or ("pass" if item.get("passed", True) else "fail")).strip().lower()
    return {
        "check_id": cid,
        "status": st,
        "entry_id": str(item.get("entry_id") or "").strip(),
        "evidence": ev,
    }


def _normalize_evidence_items(raw: Any) -> tuple[list[dict[str, str]], list[str], list[str]]:
    items: list[dict[str, str]] = []
    failed_notes: list[str] = []
    failing_ids: list[str] = []
    for raw_item in _raw_evidence_rows(raw):
        parsed = _parse_evidence_row(raw_item)
        if parsed is None:
            continue
        items.append(parsed)
        if parsed["status"] in {"fail", "failed", "defect", "blocked"}:
            target = f"entry {parsed['entry_id']}: " if parsed["entry_id"] else ""
            failed_notes.append(f"[{parsed['check_id']}] {target}{parsed['evidence']}")
            if parsed["entry_id"] and parsed["entry_id"] not in failing_ids:
                failing_ids.append(parsed["entry_id"])
    return items, failed_notes, failing_ids


def _is_empty_defect_placeholder(text: str) -> bool:
    return text.strip().rstrip(".").lower() in _EMPTY_DEFECT_MARKERS


def _normalize_defects(raw: Any, specialist_id: str) -> tuple[list[str], list[str]]:
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return [], []
    findings: list[str] = []
    entry_ids: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            cleaned = item.strip()
            if not _is_empty_defect_placeholder(cleaned):
                findings.append(f"[{specialist_id}] {cleaned}")
        elif isinstance(item, Mapping):
            detail = str(item.get("detail") or item.get("message") or item.get("issue") or "")
            detail = detail.strip()
            if not detail or _is_empty_defect_placeholder(detail):
                continue
            eid = str(item.get("entry_id") or "").strip()
            cid = str(item.get("check_id") or specialist_id).strip()
            prefix = f"[{cid}] entry {eid}: " if eid else f"[{cid}] "
            findings.append(f"{prefix}{detail}")
            if eid and eid not in entry_ids:
                entry_ids.append(eid)
    return findings, entry_ids


def parse_specialist_verdict(
    parsed: Mapping[str, Any] | None,
    specialist: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate one specialist micro-reviewer response fail-closed against bare approvals."""
    sid = str(specialist.get("specialist_id") or "adversarial_defect_hunter")
    if parsed is None:
        return {
            "specialist_id": sid,
            "verdict": "unparsed",
            "summary": "The checker response stayed outside verdict JSON.",
            "checklist_evidence": [],
            "findings": [],
            "failing_entry_ids": [],
            "bare_approval_rejected": False,
        }
    verdict = str(parsed.get("verdict") or "").strip().lower() or "unparsed"
    summary = str(parsed.get("plain_english_summary") or "").strip()
    evidence, ev_fails, ev_ids = _normalize_evidence_items(
        parsed.get("checklist_evidence") or parsed.get("checks")
    )
    defect_notes, def_ids = _normalize_defects(parsed.get("defects") or parsed.get("findings"), sid)
    findings = list(dict.fromkeys([*ev_fails, *defect_notes]))
    failing_ids = list(dict.fromkeys([*ev_ids, *def_ids]))
    bare_rejected = False
    if verdict == "approved":
        if not evidence:
            verdict = "changes_requested"
            bare_rejected = True
            msg = (
                f"Bare approval rejected for {sid}: return explicit per-check "
                "checklist_evidence confirming every check passed."
            )
            findings.append(msg)
            summary = msg
        elif findings:
            verdict = "changes_requested"
            bare_rejected = True
            msg = (
                f"Contradictory approval rejected for {sid}: resolve reported defects "
                "before approving."
            )
            summary = msg
    elif verdict == "changes_requested" and not findings and summary:
        findings.append(f"[{sid}] {summary}")
    return {
        "specialist_id": sid,
        "verdict": verdict,
        "summary": summary or "Checker completed the review.",
        "checklist_evidence": evidence,
        "findings": findings,
        "failing_entry_ids": failing_ids,
        "bare_approval_rejected": bare_rejected,
    }


__all__ = [
    "ADVERSARIAL_DEFECT_SPECIALIST",
    "DEFAULT_SKILLS_CATALOG_PATH",
    "MICRO_REVIEWER_SPECIALISTS",
    "NAMING_TAXONOMY_SPECIALIST",
    "SAFETY_MUTABILITY_SPECIALIST",
    "VALID_VERDICTS",
    "build_specialist_audit_prompt",
    "format_skill_contract_block",
    "load_skill_contracts",
    "parse_specialist_verdict",
    "render_skill_contracts_section",
    "resolve_dogfood_skill_block",
    "select_micro_reviewer_specialists",
]
