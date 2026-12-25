"""Dynamic loading and affirmative rendering of skill contracts from ``catalogs/skills/``."""

from __future__ import annotations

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


__all__ = [
    "DEFAULT_SKILLS_CATALOG_PATH",
    "format_skill_contract_block",
    "load_skill_contracts",
    "render_skill_contracts_section",
    "resolve_dogfood_skill_block",
]
