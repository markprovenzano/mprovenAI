"""Dry-run microstep harness.

Load state → project minimal context → run deterministic gates →
no-op model stub → validate → commit.
"""

from typing import Any

from harness.gates import negative_framing_detector, structural_validator
from harness.handlers.init import handle as init_handler


def project_context(state: dict[str, Any], step_name: str) -> str:
    """Minimal context projection. No conversation history."""
    return f"Step: {step_name}. Phase: {state.get('phase', 'unknown')}."


def run_step(state: dict[str, Any], step_name: str = "init") -> dict[str, Any]:
    """Execute one micro-step with zero-model stub."""
    context = project_context(state, step_name)

    # Deterministic gates first
    framing_hits = negative_framing_detector(context)
    if framing_hits:
        return {"status": "blocked", "reason": f"negative framing: {framing_hits}"}

    # No-op model stub
    delta = init_handler(state)

    # Structural validation against compact_ledger_delta
    missing = structural_validator(
        delta, ["phase_delta", "artifacts_added", "handoff_summary"]
    )
    if missing:
        return {"status": "blocked", "reason": f"missing fields: {missing}"}

    # Commit (in-memory for dry-run)
    new_state = {**state, "phase": delta["phase_delta"], "last_handoff": delta["handoff_summary"]}
    return {"status": "committed", "state": new_state, "delta": delta}
