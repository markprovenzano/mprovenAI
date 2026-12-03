"""Deterministic gates for the dry-run harness.

Negative-framing detector and structural schema check.
"""

from typing import Any


NEGATIVE_TERMS = {"do not", "never", "avoid", "don't", "stop", "forbid", "prohibit"}


def negative_framing_detector(text: str) -> list[str]:
    """Return matched negative-framing spans. Empty list means pass."""
    lower = text.lower()
    return [term for term in NEGATIVE_TERMS if term in lower]


def structural_validator(payload: dict[str, Any], required: list[str]) -> list[str]:
    """Return missing required fields. Empty list means pass."""
    return [field for field in required if field not in payload]
