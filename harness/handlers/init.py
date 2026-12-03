"""Dummy handler for the zero-model dry-run harness.

Returns a minimal delta so the loop can complete without calling a model.
"""

from typing import Any


def handle(_state: dict[str, Any]) -> dict[str, Any]:
    """Produce a no-op delta for the INIT phase."""
    return {
        "phase_delta": "INIT_COMPLETE",
        "artifacts_added": [],
        "handoff_summary": "Dry-run init completed with no model call.",
    }
