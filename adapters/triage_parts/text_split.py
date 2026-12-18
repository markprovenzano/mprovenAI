"""Split messy notes into titled idea sections."""

from __future__ import annotations

import json
from typing import Any

_IDEA_KEYS = ("title", "name", "text", "raw_text", "body")
_MIN_HEADINGS_TO_SPLIT = 2


def split_markdown(text: str, fallback_title: str) -> list[tuple[str, str]]:
    """Split markdown on two or more ``## `` headings, otherwise return one section."""
    lines = text.splitlines()
    starts = [
        index
        for index, line in enumerate(lines)
        if line.startswith("## ") and not line.startswith("###")
    ]
    if len(starts) < _MIN_HEADINGS_TO_SPLIT:
        body = text.strip()
        return [(fallback_title, body)] if body else []
    sections: list[tuple[str, str]] = []
    _append_preamble(sections, lines, starts[0], fallback_title)
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(lines)
        title = lines[start][3:].strip() or f"{fallback_title}-{index + 1}"
        body = "\n".join(lines[start:end]).strip()
        if body:
            sections.append((title, body))
    return sections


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
    if preamble:
        sections.append((fallback_title, preamble))


def json_sections(text: str, fallback_title: str) -> list[tuple[str, str]]:
    """Split a JSON idea list, or treat the file as one section."""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return split_markdown(text, fallback_title)
    records = _idea_records(payload)
    if records is None:
        body = text.strip()
        return [(fallback_title, body)] if body else []
    sections: list[tuple[str, str]] = []
    for index, record in enumerate(records):
        title = str(record.get("title") or record.get("name") or f"{fallback_title}-{index + 1}")
        raw_body = record.get("raw_text", record.get("text", record.get("body")))
        rendered = (
            raw_body
            if isinstance(raw_body, str) and raw_body.strip()
            else json.dumps(record, sort_keys=True)
        )
        if rendered.strip():
            sections.append((title.strip() or fallback_title, rendered.strip()))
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
