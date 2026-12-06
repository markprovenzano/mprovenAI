"""Dummy handler for the zero-model dry-run harness.

Returns a deterministic delta driven by the current Ledger phase so the loop
can walk from INIT to COMPLETE without calling a model.
"""

from typing import Any

from mprovenAI.harness.validate import build_step_decision

PHASE_TRANSITIONS: dict[str, tuple[str, str]] = {
    "INIT": ("INIT_COMPLETE", "Dry-run init completed deterministically."),
    "INIT_COMPLETE": ("COMPLETE", "Dry-run finalization reached COMPLETE deterministically."),
    "COMPLETE": ("COMPLETE", "Dry-run ledger remained at COMPLETE deterministically."),
}


def handle(state: dict[str, Any]) -> dict[str, Any]:
    """Produce a deterministic delta driven by the current Ledger phase."""
    phase = str(state.get("phase", "INIT"))
    next_phase, summary = PHASE_TRANSITIONS.get(
        phase,
        ("INIT_COMPLETE", "Dry-run init completed deterministically."),
    )
    return build_step_decision(
        phase_delta=next_phase,
        handoff_summary=summary,
    )
