"""Pure Ledger-to-context projection with explicit interfaces.

Projects only the minimal Ledger slice required for the current microstep so
stateless agents receive deterministic prompts free of raw history fields.
Skill metadata enters only through explicit caller-supplied interfaces.
"""

from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from typing import Any

LEDGER_SLICE_FIELDS: tuple[str, ...] = (
    "phase",
    "open_questions",
    "artifacts",
    "attempt_counts",
)

SkillLoader = Callable[[str], str]


def project_ledger_slice(
    state: Mapping[str, Any],
    step_name: str,
    *,
    include_fields: Sequence[str] = ("phase",),
    skill_names: Sequence[str] = (),
    skill_loader: SkillLoader | None = None,
) -> dict[str, Any]:
    """Return a fresh minimal projection payload from the Ledger state.

    Keeps only whitelisted Ledger fields requested in ``include_fields`` and
    deep-copies values so downstream consumers leave the source state intact.
    """
    allowed = set(LEDGER_SLICE_FIELDS)
    ledger_slice: dict[str, Any] = {}
    for field in include_fields:
        if field in allowed and field in state:
            ledger_slice[field] = deepcopy(state[field])

    if "phase" in include_fields and "phase" not in ledger_slice:
        ledger_slice["phase"] = "unknown"

    projected: dict[str, Any] = {
        "step": step_name,
        "ledger_slice": ledger_slice,
    }
    normalized_skills = list(dict.fromkeys(name.strip() for name in skill_names if name.strip()))
    if normalized_skills:
        projected["skills"] = [
            skill_loader(name) if skill_loader is not None else name for name in normalized_skills
        ]
    return projected


def render_projected_prompt(projected: Mapping[str, Any]) -> str:
    """Render a projected slice dictionary into a compact deterministic prompt."""
    step = str(projected.get("step", "unknown"))
    ledger_slice = projected.get("ledger_slice", {})
    is_mapping = isinstance(ledger_slice, Mapping)
    phase = str(ledger_slice.get("phase", "unknown")) if is_mapping else "unknown"

    parts = [f"Step: {step}. Phase: {phase}."]
    if isinstance(ledger_slice, Mapping):
        for field in LEDGER_SLICE_FIELDS:
            if field == "phase" or field not in ledger_slice:
                continue
            parts.append(f"{field}: {ledger_slice[field]}.")

    skills = projected.get("skills")
    if isinstance(skills, Sequence) and not isinstance(skills, str | bytes) and skills:
        joined = "; ".join(str(item) for item in skills)
        parts.append(f"Skills: {joined}.")

    return " ".join(parts)


def project_context(
    state: Mapping[str, Any],
    step_name: str,
    *,
    include_fields: Sequence[str] = ("phase",),
    skill_names: Sequence[str] = (),
    skill_loader: SkillLoader | None = None,
) -> str:
    """Project a minimal prompt string directly from Ledger state and step name."""
    projected = project_ledger_slice(
        state,
        step_name,
        include_fields=include_fields,
        skill_names=skill_names,
        skill_loader=skill_loader,
    )
    return render_projected_prompt(projected)
