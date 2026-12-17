"""Normalize patch operations and render ordered same-file surgical ``replace`` hunks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

VALID_PATCH_ACTIONS: frozenset[str] = frozenset({"write", "replace", "delete"})
_STRUCTURAL_PREFIXES: tuple[str, ...] = ("#", "- ", "* ", "def ", "class ")


@dataclass(frozen=True)
class PatchOperation:
    """One normalized file write, surgical replace, or delete operation within a patch set."""

    path: str
    action: str = "write"
    content: str | None = None
    old_text: str | None = None
    new_text: str | None = None


def _validate_action_fields(
    action: str, content_val: Any, old_val: Any, new_val: Any, index: int
) -> str | None:
    """Verify action-specific payload fields for ``write``, ``replace``, and ``delete``."""
    if action == "write" and not isinstance(content_val, str):
        return f"patches[{index}]: write action requires string content"
    if action == "replace":
        if not isinstance(old_val, str) or not old_val:
            return f"patches[{index}]: replace action requires non-empty string old_text"
        if not isinstance(new_val, str):
            return f"patches[{index}]: replace action requires string new_text"
    return None


def _normalize_single_operation(
    item: PatchOperation | Mapping[str, Any], index: int
) -> tuple[PatchOperation | None, str | None]:
    """Validate and normalize one patch entry into a ``PatchOperation``."""
    if isinstance(item, PatchOperation):
        path_val: Any = item.path
        action_val, content_val = item.action, item.content
        old_val, new_val = item.old_text, item.new_text
    elif isinstance(item, Mapping):
        path_val, action_val = item.get("path"), item.get("action", "write")
        content_val = item.get("content")
        old_val, new_val = item.get("old_text"), item.get("new_text")
    else:
        return None, f"patches[{index}]: expected mapping or PatchOperation"
    if not isinstance(path_val, str) or not path_val.strip():
        return None, f"patches[{index}]: required non-empty string path"
    action = str(action_val).strip().lower()
    if action not in VALID_PATCH_ACTIONS:
        return None, f"patches[{index}]: action {action!r} outside {sorted(VALID_PATCH_ACTIONS)}"
    field_err = _validate_action_fields(action, content_val, old_val, new_val, index)
    if field_err is not None:
        return None, field_err
    return PatchOperation(
        path=path_val.strip(),
        action=action,
        content=content_val if action == "write" else None,
        old_text=old_val if action == "replace" else None,
        new_text=new_val if action == "replace" else None,
    ), None


def normalize_patch_operations(
    raw_patches: Sequence[PatchOperation | Mapping[str, Any]],
) -> tuple[tuple[PatchOperation, ...], tuple[str, ...]]:
    """Normalize raw patch mappings into typed operations while collecting schema errors."""
    if isinstance(raw_patches, str | bytes) or not raw_patches:
        return (), ("patches: required non-empty sequence of patch operations",)
    operations: list[PatchOperation] = []
    violations: list[str] = []
    for index, item in enumerate(raw_patches):
        op, err = _normalize_single_operation(item, index)
        if err is not None:
            violations.append(err)
        elif op is not None:
            operations.append(op)
    return tuple(operations), tuple(violations)


def _adapt_newlines(original_text: str, old_text: str, new_text: str) -> tuple[str, str]:
    """Align LF anchors and replacements with CRLF files to preserve surrounding line endings."""
    if "\r\n" not in original_text:
        return old_text, new_text
    adapted_old = old_text.replace("\n", "\r\n") if "\r\n" not in old_text else old_text
    need_crlf = "\n" in new_text and "\r\n" not in new_text
    return adapted_old, new_text.replace("\n", "\r\n") if need_crlf else new_text


def _has_mid_line_boundary_violation(original_text: str, match_old: str, match_new: str) -> bool:
    """Return True when a multi-line or structural replace slices an existing source line."""
    start = original_text.index(match_old)
    end = start + len(match_old)
    starts_ok = start == 0 or original_text[start - 1] == "\n"
    ends_ok = end == len(original_text) or match_old.endswith("\n") or original_text[end] in "\r\n"
    if starts_ok and ends_ok:
        return False
    if "\n" in (match_old + match_new):
        return True
    return starts_ok and match_old.lstrip().startswith(_STRUCTURAL_PREFIXES)


def _load_replace_text(
    target: Path, rel_posix: str, source_text: str | None
) -> tuple[str | None, str | None]:
    """Return buffered text, or read the UTF-8 target when this is the first hunk."""
    if source_text is not None:
        return source_text, None
    if not target.is_file():
        return None, (
            f"patch: replace target file missing ({rel_posix!r}); "
            "confirm the path or use action 'write' for new files"
        )
    try:
        return target.read_bytes().decode("utf-8"), None
    except (OSError, UnicodeDecodeError) as exc:
        return None, (
            f"patch: replace target unreadable as UTF-8 text ({rel_posix!r}: {type(exc).__name__})"
        )


def render_replace_content(
    target: Path, rel_posix: str, op: PatchOperation, *, source_text: str | None = None
) -> tuple[str | None, str | None]:
    """Validate and render one surgical ``replace`` operation ahead of touching disk."""
    original_text, read_err = _load_replace_text(target, rel_posix, source_text)
    if read_err is not None or original_text is None:
        return None, read_err
    old_anchor, new_repl = op.old_text or "", op.new_text if op.new_text is not None else ""
    match_old, match_new = _adapt_newlines(original_text, old_anchor, new_repl)
    match_count = original_text.count(match_old)
    if match_count == 0:
        return None, (
            f"patch: replace old_text matched 0 times in {rel_posix!r}; "
            "supply an exact anchor present in the target file"
        )
    if match_count > 1:
        return None, (
            f"patch: replace old_text matched {match_count} times in {rel_posix!r}; "
            "supply a more specific unique anchor with surrounding context"
        )
    if _has_mid_line_boundary_violation(original_text, match_old, match_new):
        return None, (
            f"patch: replace old_text in {rel_posix!r} aligns mid-line; "
            "include the complete source line(s) from start to end in old_text and new_text"
        )
    return original_text.replace(match_old, match_new, 1), None


def _remember_render(
    rendered: list[tuple[PatchOperation, Path, str, str | None]],
    indexes: dict[str, int],
    item: tuple[PatchOperation, Path, str, str | None],
) -> None:
    """Keep one in-memory buffer per path so later replace hunks chain in order."""
    prior = indexes.get(item[2])
    if prior is None:
        indexes[item[2]] = len(rendered)
        rendered.append(item)
    else:
        rendered[prior] = item


def resolve_batch_contents(
    validated: Sequence[tuple[PatchOperation, Path, str]],
) -> tuple[list[tuple[PatchOperation, Path, str, str | None]], list[str]]:
    """Pre-flight render every target, chaining same-file replace hunks in memory."""
    rendered: list[tuple[PatchOperation, Path, str, str | None]] = []
    errors: list[str] = []
    buffers: dict[str, str] = {}
    indexes: dict[str, int] = {}
    for op, target, rel_posix in validated:
        if op.action in {"delete", "write"}:
            text = None if op.action == "delete" else op.content
            _remember_render(rendered, indexes, (op, target, rel_posix, text))
            continue
        updated, err = render_replace_content(
            target, rel_posix, op, source_text=buffers.get(rel_posix)
        )
        if err is not None or updated is None:
            errors.append(err or f"patch: replace rendering failed ({rel_posix!r})")
            continue
        buffers[rel_posix] = updated
        _remember_render(rendered, indexes, (op, target, rel_posix, updated))
    return rendered, errors


__all__ = [
    "VALID_PATCH_ACTIONS",
    "PatchOperation",
    "normalize_patch_operations",
    "render_replace_content",
    "resolve_batch_contents",
]
