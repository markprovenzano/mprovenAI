"""Normalized intake records for idea triage."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass


@dataclass(frozen=True)
class IntakeItem:
    """One raw idea normalized across path and document sources."""

    item_id: str
    source_type: str
    source_ref: str
    title: str
    raw_text: str
    content_hash: str


def content_hash(text: str) -> str:
    """Return the SHA-256 hex digest of stripped idea text."""
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def make_item(*, source_type: str, source_ref: str, title: str, raw_text: str) -> IntakeItem:
    """Build one intake item whose id is a prefix of its content hash."""
    digest = content_hash(raw_text)
    return IntakeItem(
        item_id=digest[:12],
        source_type=source_type,
        source_ref=source_ref,
        title=title.strip() or "untitled idea",
        raw_text=raw_text.strip(),
        content_hash=digest,
    )
