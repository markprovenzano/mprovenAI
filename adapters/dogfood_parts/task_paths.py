"""Discover existing workspace files named in a dogfood task prompt."""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

_FILE_TOKEN = re.compile(
    r"(?<![\w@])((?:[\w.-]+[/\\])*)([\w.-]+\.[A-Za-z][A-Za-z0-9]{0,7})(?![\w./\\])"
)
_SKIP_DIRS = frozenset(
    {".git", ".venv", "__pycache__", "node_modules", ".mypy_cache", ".ruff_cache"}
)
_MAX_BASENAME_MATCHES = 8


def _inside_workspace(root: Path, candidate: Path) -> str | None:
    """Return a POSIX path when ``candidate`` is an existing file inside ``root``."""
    try:
        resolved_root = root.resolve()
        resolved = candidate.resolve()
        relative = resolved.relative_to(resolved_root)
    except (OSError, ValueError):
        return None
    if not resolved.is_file():
        return None
    if any(part in _SKIP_DIRS for part in relative.parts):
        return None
    return relative.as_posix()


def _matches_for_token(root: Path, token: str) -> list[str]:
    """Resolve one named token to existing workspace files."""
    normalized = token.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if not normalized or ".." in Path(normalized).parts or normalized.startswith("/"):
        raw = Path(token)
        if raw.is_absolute():
            absolute = _inside_workspace(root, raw)
            return [absolute] if absolute else []
        return []
    direct = _inside_workspace(root, root / normalized)
    if direct is not None:
        return [direct]
    if "/" in normalized:
        return []
    matches: list[str] = []
    for candidate in sorted(root.rglob(Path(normalized).name)):
        relative = _inside_workspace(root, candidate)
        if relative is None:
            continue
        matches.append(relative)
        if len(matches) >= _MAX_BASENAME_MATCHES:
            break
    return matches


def discover_existing_task_files(workspace_root: Path | str, task_prompt: str) -> list[str]:
    """Return existing workspace files whose paths are named in ``task_prompt``."""
    root = Path(workspace_root)
    if not root.is_dir():
        return []
    ordered: list[str] = []
    seen: set[str] = set()
    for match in _FILE_TOKEN.finditer(task_prompt or ""):
        for relative in _matches_for_token(root, match.group(0)):
            if relative in seen:
                continue
            seen.add(relative)
            ordered.append(relative)
    return ordered


def merge_task_target_files(
    workspace_root: Path | str,
    task_prompt: str,
    explicit_targets: Sequence[str | Path] = (),
) -> tuple[str, ...]:
    """Place explicit targets first, then existing files named in the task."""
    ordered: list[str] = []
    seen: set[str] = set()
    for item in explicit_targets:
        text = str(item).strip()
        if text and text not in seen:
            seen.add(text)
            ordered.append(text)
    for relative in discover_existing_task_files(workspace_root, task_prompt):
        if relative not in seen:
            seen.add(relative)
            ordered.append(relative)
    return tuple(ordered)


__all__ = [
    "discover_existing_task_files",
    "merge_task_target_files",
]
