"""Dry-run microstep harness.

Load state -> project minimal context -> run deterministic gates ->
pluggable step handler -> validate -> commit to disk.
"""

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from harness.gates import (
    conversation_history_hits,
    negative_framing_detector,
    projected_payload_history_hits,
    stateful_drift_detector,
)
from harness.handlers.init import handle as init_handler
from harness.skills import load_skill_summary, resolve_step_skills
from harness.validate import validate_ledger_state, validate_step_decision
from projection.project import SkillLoader, project_ledger_slice, render_projected_prompt

LEDGER_PATH = Path("ledger/current.json")

StepHandler = Callable[[dict[str, Any]], Any]


def load_state(ledger_path: Path | None = None) -> dict[str, Any]:
    """Reconstruct active state solely from the local Ledger file.

    Creates a minimal valid state when the file is absent on disk.
    """
    target_path = ledger_path or LEDGER_PATH
    if not target_path.exists():
        return {
            "phase": "INIT",
            "open_questions": [],
            "artifacts": [],
            "attempt_counts": {},
            "audit_log": [],
        }
    with target_path.open(encoding="utf-8") as f:
        return json.load(f)


def _check_pre_call_gates(projected: Mapping[str, Any], context: str) -> str | None:
    """Run zero-token deterministic gates on the projected payload and rendered prompt."""
    payload_history = projected_payload_history_hits(projected)
    if payload_history:
        return f"conversation history keys in projected payload: {payload_history}"

    history_hits = conversation_history_hits(context)
    if history_hits:
        return f"conversation history in context: {history_hits}"

    framing_hits = negative_framing_detector(context)
    if framing_hits:
        return f"negative framing in context: {framing_hits}"

    drift_hits = stateful_drift_detector(context)
    if drift_hits:
        return f"stateful drift in context: {drift_hits}"

    return None


def _build_candidate_ledger(state: Mapping[str, Any], delta: Any) -> dict[str, Any] | None:
    """Build the next Ledger snapshot when delta and state container types are valid."""
    if not isinstance(delta, dict) or "phase_delta" not in delta:
        return None
    artifacts = state.get("artifacts", [])
    added = delta.get("artifacts_added", [])
    audit_log = state.get("audit_log", [])
    if not all(isinstance(field, list) for field in (artifacts, added, audit_log)):
        return None
    return {
        **state,
        "phase": delta["phase_delta"],
        "artifacts": artifacts + added,
        "audit_log": audit_log + [delta],
    }


def _check_post_call_gates(delta: Any, new_state: Mapping[str, Any] | None) -> str | None:
    """Validate step decision schema, output gates, and resulting Ledger state."""
    validation_errors = validate_step_decision(delta)
    if validation_errors:
        return f"schema validation failed: {validation_errors}"

    output_text = " ".join(
        str(delta[field])
        for field in ("handoff_summary", "next_step")
        if field in delta and isinstance(delta[field], str)
    )
    output_checks = [
        ("negative framing in output", negative_framing_detector(output_text)),
        ("stateful drift in output", stateful_drift_detector(output_text)),
        ("conversation history in output", conversation_history_hits(output_text)),
    ]
    for label, hits in output_checks:
        if hits:
            return f"{label}: {hits}"

    if new_state is None:
        return "ledger validation failed: candidate state unavailable"
    ledger_errors = validate_ledger_state(new_state)
    if ledger_errors:
        return f"ledger validation failed: {ledger_errors}"

    return None


def _default_skill_loader(skill_name: str) -> str:
    """Load and validate a disk skill summary using the default skills directory."""
    return load_skill_summary(skill_name)


def _resolve_step_handler(handler: StepHandler | None) -> StepHandler:
    """Return the caller-supplied step handler or fall back to init_handler."""
    return init_handler if handler is None else handler


def run_step(  # noqa: PLR0913
    state: dict[str, Any] | None = None,
    step_name: str = "init",
    ledger_path: Path | None = None,
    skill_names: Sequence[str] | None = None,
    skill_loader: SkillLoader | None = None,
    handler: StepHandler | None = None,
) -> dict[str, Any]:
    """Execute one microstep through the 6-step deterministic harness loop."""
    target_path = ledger_path or LEDGER_PATH
    # Step 1: Load state solely from disk Ledger
    if state is None:
        state = load_state(target_path)

    # Step 2: Project minimal context and validated skill contract via explicit interface
    active_skills = resolve_step_skills(step_name) if skill_names is None else tuple(skill_names)
    loader: SkillLoader = _default_skill_loader if skill_loader is None else skill_loader
    try:
        projected = project_ledger_slice(
            state,
            step_name,
            skill_names=active_skills,
            skill_loader=loader,
        )
    except (FileNotFoundError, ValueError) as exc:
        return {"status": "blocked", "reason": f"skill contract failed: {exc}"}

    context = render_projected_prompt(projected)

    # Step 3: Deterministic gates first (on projected payload and rendered prompt)
    pre_call_reason = _check_pre_call_gates(projected, context)
    if pre_call_reason is not None:
        return {"status": "blocked", "reason": pre_call_reason}

    # Step 4: Pluggable step handler (projected slice contract only, defaults to init_handler)
    active_handler = _resolve_step_handler(handler)
    delta = active_handler(projected["ledger_slice"])

    # Step 5: Deterministic schema validation, output gates, and Ledger validation before commit
    new_state = _build_candidate_ledger(state, delta)
    post_call_reason = _check_post_call_gates(delta, new_state)
    if post_call_reason is not None or new_state is None:
        return {"status": "blocked", "reason": post_call_reason or "ledger validation failed"}

    # Step 6: Commit to disk atomically so mid-write interruptions preserve the last Ledger
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_suffix(f"{target_path.suffix}.tmp")
    tmp_path.write_text(json.dumps(new_state, indent=2), encoding="utf-8")
    tmp_path.replace(target_path)

    return {
        "status": "committed",
        "state": new_state,
        "delta": delta,
        "path": str(target_path),
        "skills": list(active_skills),
    }
