"""Deterministic gates for the dry-run harness.

Negative-framing detector, stateful-drift detector, and structural schema check.
"""

import re
from typing import Any

NEGATIVE_TERMS = {"do not", "never", "avoid", "don't", "stop", "forbid", "prohibit"}

# Phrases that imply persistent agent memory or hard-coded model identity outside a catalog entry.
STATEFUL_DRIFT_PATTERNS = [
    r"\bI remember\b",
    r"\bwe previously decided\b",
    r"\blast time we\b",
    r"\bGrok (said|thinks|decided)\b",
    r"\bGemini (said|thinks|decided)\b",
    r"\bas Grok\b",
    r"\bas Gemini\b",
]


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


def stateful_drift_detector(text: str) -> list[str]:
    """Return matched phrases that imply persistent agent memory or hard-coded model identity.

    Empty list means pass. Model names are allowed only when they appear as selectable catalog entries.
    """
    hits = []
    for pattern in STATEFUL_DRIFT_PATTERNS:
        if re.search(pattern, text, re.IGNORECASE):
            hits.append(pattern)
    return hits


def structural_validator(payload: dict[str, Any], required: list[str]) -> list[str]:
    """Return missing required fields. Empty list means pass."""
    return [field for field in required if field not in payload]
