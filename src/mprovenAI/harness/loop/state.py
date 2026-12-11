"""Ledger load, open-question merge, and candidate snapshot assembly."""

import json
from collections.abc import (
    Mapping,
    Sequence,
)
from pathlib import Path
from typing import Any

from mprovenAI.harness.loop.context import LEDGER_PATH
from mprovenAI.harness.runtime_policy import (
    MAX_LEDGER_ROADBLOCKS,
    apply_roadblock_persistence_to_ledger,
)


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


def _merge_open_questions(state: Mapping[str, Any], delta: Mapping[str, Any]) -> list[str] | None:
    """Merge open_questions_added and open_questions_resolved onto Ledger open_questions."""
    raw_existing = state.get("open_questions", [])
    if not isinstance(raw_existing, list):
        return None
    questions = [str(item) for item in raw_existing]
    resolved = delta.get("open_questions_resolved")
    if isinstance(resolved, list):
        resolved_set = {str(item) for item in resolved}
        questions = [item for item in questions if item not in resolved_set]
    added = delta.get("open_questions_added")
    if isinstance(added, list):
        for item in added:
            text = str(item)
            if text not in questions:
                questions.append(text)
    return questions


def _build_candidate_ledger(  # noqa: PLR0913
    state: Mapping[str, Any],
    delta: Any,
    *,
    step_name: str,
    attempts_increment: int = 1,
    roadblocks: Sequence[Mapping[str, Any]] = (),
    roadblock_policy: Mapping[str, Any] | None = None,
    roadblock_log_ref: str | None = None,
) -> dict[str, Any] | None:
    """Build the next Ledger snapshot with durable attempt_counts and selectable roadblocks."""
    if not isinstance(delta, dict) or "phase_delta" not in delta:
        return None
    artifacts = state.get("artifacts", [])
    added = delta.get("artifacts_added", [])
    audit_log = state.get("audit_log", [])
    raw_attempts = state.get("attempt_counts", {})
    if not all(isinstance(val, list) for val in (artifacts, added, audit_log)):
        return None
    if not isinstance(raw_attempts, dict):
        return None

    questions = _merge_open_questions(state, delta)
    if questions is None:
        return None

    attempt_counts = dict(raw_attempts)
    previous = attempt_counts.get(step_name, 0)
    if isinstance(previous, int) and not isinstance(previous, bool) and previous >= 0:
        attempt_counts[step_name] = previous + max(1, attempts_increment)

    candidate: dict[str, Any] = {
        **state,
        "phase": delta["phase_delta"],
        "open_questions": questions,
        "artifacts": artifacts + added,
        "attempt_counts": attempt_counts,
        "audit_log": audit_log + [delta],
    }
    effective_policy = (
        roadblock_policy
        if isinstance(roadblock_policy, Mapping)
        else {"mode": "ledger_embedded", "max_ledger_entries": MAX_LEDGER_ROADBLOCKS}
    )
    return apply_roadblock_persistence_to_ledger(
        candidate,
        roadblocks,
        policy=effective_policy,
        log_ref=roadblock_log_ref,
    )
