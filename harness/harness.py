"""Dry-run microstep harness.

Load state → project minimal context → run deterministic gates →
no-op model stub → validate → commit to disk.
"""

import json
import re
from pathlib import Path
from typing import Any

from harness.gates import negative_framing_detector, structural_validator
from harness.handlers.init import handle as init_handler

LEDGER_PATH = Path("ledger/current.json")

HISTORY_MARKERS = [
    r"conversation history",
    r"previous turns",
    r"chat log",
    r"prior messages",
]


def load_state(ledger_path: Path | None = None) -> dict[str, Any]:
    """Reconstruct active state solely from the local Ledger file.

    Creates a minimal valid state if the file does not exist.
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


def project_context(state: dict[str, Any], step_name: str) -> str:
    """Minimal context projection. No conversation history."""
    return f"Step: {step_name}. Phase: {state.get('phase', 'unknown')}."


def conversation_history_hits(text: str) -> list[str]:
    """Return history markers found in the projected context."""
    lower = text.lower()
    return [m for m in HISTORY_MARKERS if re.search(m, lower)]


def run_step(
    state: dict[str, Any] | None = None,
    step_name: str = "init",
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    """Execute one micro-step with zero-model stub."""
    target_path = ledger_path or LEDGER_PATH
    if state is None:
        state = load_state(target_path)

    context = project_context(state, step_name)

    # Deterministic gates first (on projected context)
    history_hits = conversation_history_hits(context)
    if history_hits:
        return {"status": "blocked", "reason": f"conversation history in context: {history_hits}"}

    framing_hits = negative_framing_detector(context)
    if framing_hits:
        return {"status": "blocked", "reason": f"negative framing in context: {framing_hits}"}

    # No-op model stub (narrow contract: projected slice only)
    delta = init_handler({"phase": state.get("phase")})

    # Structural validation against compact_ledger_delta
    missing = structural_validator(delta, ["phase_delta", "artifacts_added", "handoff_summary"])
    if missing:
        return {"status": "blocked", "reason": f"missing fields: {missing}"}

    # Handoff presence
    summary = delta.get("handoff_summary", "")
    if not summary or not str(summary).strip():
        return {"status": "blocked", "reason": "missing or empty handoff_summary"}

    # Negative-framing detector also runs on handler output before commit
    output_hits = negative_framing_detector(summary)
    if output_hits:
        return {"status": "blocked", "reason": f"negative framing in output: {output_hits}"}

    # Commit to disk atomically so crashes mid-write leave the last Ledger intact
    new_state = {
        **state,
        "phase": delta["phase_delta"],
        "artifacts": state.get("artifacts", []) + delta.get("artifacts_added", []),
        "audit_log": state.get("audit_log", []) + [delta],
    }
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_suffix(f"{target_path.suffix}.tmp")
    tmp_path.write_text(json.dumps(new_state, indent=2), encoding="utf-8")
    tmp_path.replace(target_path)

    return {"status": "committed", "state": new_state, "delta": delta, "path": str(target_path)}
