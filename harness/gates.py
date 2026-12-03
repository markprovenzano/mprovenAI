"""Deterministic gates for the dry-run harness.

Negative-framing detector and structural schema check.
"""

import re
from typing import Any


NEGATIVE_TERMS = {"do not", "never", "avoid", "don't", "stop", "forbid", "prohibit"}


def negative_framing_detector(text: str) -> list[str]:
    """Return matched negative-framing terms. Empty list means pass.

    Uses word boundaries so substrings such as 'whenever' do not match 'never'.
    """
    lower = text.lower()
    hits = []
    for term in NEGATIVE_TERMS:
        pattern = r"\b" + re.escape(term) + r"\b"
        if re.search(pattern, lower):
            hits.append(term)
    return hits


def structural_validator(payload: dict[str, Any], required: list[str]) -> list[str]:
    """Return missing required fields. Empty list means pass."""
    return [field for field in required if field not in payload]
