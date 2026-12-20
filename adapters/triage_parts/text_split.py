"""Split messy notes into titled idea sections."""

from __future__ import annotations

import json
import re
from typing import Any

_IDEA_KEYS = ("title", "name", "text", "raw_text", "body")
_HEADING_LINE_RE = re.compile(r"^#{1,6}\s+")
_STAMP = "[Triage:"


def _is_heading_line(line: str) -> bool:
    """Return True for Markdown ATX headings (``# `` through ``###### ``)."""
    return bool(_HEADING_LINE_RE.match(line.strip()))


def section_is_actionable(title: str, body: str) -> bool:
    """Return True when a section has non-heading body text and carries no triage stamp."""
    if _STAMP in title:
        return False
    content = [
        line.strip() for line in body.splitlines() if line.strip() and not _is_heading_line(line)
    ]
    if not content:
        return False
    return not content[0].startswith(_STAMP)


def split_markdown(text: str, fallback_title: str) -> list[tuple[str, str]]:
    """Split markdown on ``## `` card headings, ignoring bare title-only headings."""
    lines = text.splitlines()
    starts = [
        index
        for index, line in enumerate(lines)
        if line.startswith("## ") and not line.startswith("###")
    ]
    if not starts:
        return _single_section(text, fallback_title)
    sections: list[tuple[str, str]] = []
    _append_preamble(sections, lines, starts[0], fallback_title)
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(lines)
        title = lines[start][3:].strip() or f"{fallback_title}-{index + 1}"
        body = "\n".join(lines[start:end]).strip()
        _append_section(sections, title, body)
    return sections


def _single_section(text: str, fallback_title: str) -> list[tuple[str, str]]:
    """Return one section when the note has body text below any title line."""
    body = text.strip()
    if section_is_actionable(fallback_title, body):
        return [(fallback_title, body)]
    return []


def _append_section(sections: list[tuple[str, str]], title: str, body: str) -> None:
    """Append a section that still needs classification."""
    if section_is_actionable(title, body):
        sections.append((title, body))


def _append_preamble(
    sections: list[tuple[str, str]],
    lines: list[str],
    first_heading: int,
    fallback_title: str,
) -> None:
    """Keep leading text ahead of the first heading as its own section."""
    if first_heading <= 0:
        return
    preamble = "\n".join(lines[:first_heading]).strip()
    _append_section(sections, fallback_title, preamble)


def json_sections(text: str, fallback_title: str) -> list[tuple[str, str]]:
    """Split a JSON idea list, or treat the file as one section."""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return split_markdown(text, fallback_title)
    records = _idea_records(payload)
    if records is None:
        return _single_section(text, fallback_title)
    sections: list[tuple[str, str]] = []
    for index, record in enumerate(records):
        title = str(record.get("title") or record.get("name") or f"{fallback_title}-{index + 1}")
        raw_body = record.get("raw_text", record.get("text", record.get("body")))
        rendered = (
            raw_body
            if isinstance(raw_body, str) and raw_body.strip()
            else json.dumps(record, sort_keys=True)
        )
        _append_section(sections, title.strip() or fallback_title, rendered.strip())
    return sections


def _idea_records(payload: Any) -> list[dict[str, Any]] | None:
    """Return a list of idea objects when the payload is an idea collection."""
    if isinstance(payload, list) and _all_idea_objects(payload):
        return payload
    if isinstance(payload, dict):
        for key in ("ideas", "items", "entries"):
            value = payload.get(key)
            if isinstance(value, list) and _all_idea_objects(value):
                return value
    return None


def _all_idea_objects(records: list[Any]) -> bool:
    """Return True when every record looks like an idea object."""
    if not records:
        return False
    return all(
        isinstance(item, dict) and any(key in item for key in _IDEA_KEYS) for item in records
    )
