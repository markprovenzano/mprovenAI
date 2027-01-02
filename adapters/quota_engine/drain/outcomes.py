"""Typed canonical drain item outcome enum for exhaustive state and budget accounting."""

from __future__ import annotations

from enum import StrEnum


class DrainOutcome(StrEnum):
    """Canonical outcomes emitted by ``run_drain_wave_item``."""

    DONE = "done"
    FAILED = "failed"
    HALTED = "halted"
    CHECKER_SKIPPED = "checker_skipped"
    SKIP = "skip"
    POST_RESET_SKIP = "post_reset_skip"


def parse_drain_outcome(value: DrainOutcome | str) -> DrainOutcome:
    """Coerce a canonical drain outcome string or ``DrainOutcome`` member fail-closed."""
    return value if isinstance(value, DrainOutcome) else DrainOutcome(value)


__all__ = ["DrainOutcome", "parse_drain_outcome"]
