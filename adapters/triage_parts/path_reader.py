"""Recursive reader for ``.md``, ``.txt``, and ``.json`` idea files."""

from __future__ import annotations

import os
from pathlib import Path

from .items import IntakeItem, make_item
from .text_split import json_sections, split_markdown

_SUFFIXES = frozenset({".md", ".txt", ".json"})
_SKIP_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__"})


def read_intake_path(path: Path | str) -> list[IntakeItem]:
    """Read one file or walk a directory of idea notes."""
    target = Path(path).expanduser()
    if not target.exists():
        return []
    root = target if target.is_dir() else target.parent
    items: list[IntakeItem] = []
    for file_path in _candidate_files(target):
        items.extend(_items_from_file(file_path, root))
    return items


def _candidate_files(target: Path) -> list[Path]:
    """Return supported files under ``target`` in stable order."""
    if target.is_file():
        return [target] if target.suffix.lower() in _SUFFIXES else []
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(target):
        dirnames[:] = sorted(
            name for name in dirnames if name not in _SKIP_DIRS and not name.startswith(".")
        )
        for name in sorted(filenames):
            file_path = Path(dirpath) / name
            if file_path.suffix.lower() in _SUFFIXES:
                found.append(file_path)
    return found


def _items_from_file(path: Path, root: Path) -> list[IntakeItem]:
    """Turn one supported file into intake items."""
    text = path.read_text(encoding="utf-8", errors="replace")
    fallback = path.stem or "idea"
    if path.suffix.lower() == ".json":
        sections = json_sections(text, fallback)
    else:
        sections = split_markdown(text, fallback)
    source = _relative_ref(path, root)
    count = len(sections)
    items: list[IntakeItem] = []
    for index, (title, body) in enumerate(sections):
        if not body.strip():
            continue
        items.append(
            make_item(
                source_type="path",
                source_ref=_section_ref(source, index, count),
                title=title,
                raw_text=body,
            )
        )
    return items


def _relative_ref(path: Path, root: Path) -> str:
    """Return a POSIX path relative to the intake root when possible."""
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def _section_ref(source: str, index: int, count: int) -> str:
    """Keep a single-section file on its path and number split sections."""
    if count <= 1:
        return source
    return f"{source}#{index + 1}"
