"""Workspace-confined atomic file patcher with snapshot rollback for dogfood runs.

Confines every write, surgical replace, and delete strictly inside ``workspace_root``
via ``resolve_confined_path``, blocks ``.git/`` and symlink escapes ahead of any disk
mutation, applies ordered same-file ``replace`` hunks to one in-memory buffer, snapshots
original bytes, and restores clean state on failure or rollback.
"""

from __future__ import annotations

import difflib
import os
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.dogfood_parts.patch_ops import (
    VALID_PATCH_ACTIONS,
    PatchOperation,
    normalize_patch_operations,
    render_replace_content,
    resolve_batch_contents,
)
from adapters.sandbox import resolve_confined_path
from mprovenAI.harness.runtime_policy import redact_payload_values

PROTECTED_PATH_SEGMENTS: frozenset[str] = frozenset({".git"})
CATALOG_PATH_SEGMENT = "catalogs"
DEFAULT_MAX_DIFF_CHARS = 8192


@dataclass(frozen=True)
class FileSnapshot:
    """Captured pre-patch state of one workspace file for deterministic rollback."""

    relative_path: str
    resolved_path: Path
    existed: bool
    original_bytes: bytes | None


@dataclass(frozen=True)
class WorkspaceSnapshot:
    """Complete pre-patch snapshot covering modified files and newly created directories."""

    workspace_root: Path
    files: tuple[FileSnapshot, ...]
    created_dirs: tuple[Path, ...]


@dataclass(frozen=True)
class PatchApplyResult:
    """Structured outcome of validating and atomically applying a candidate patch set."""

    applied: bool
    changed_files: tuple[str, ...]
    snapshot: WorkspaceSnapshot | None
    violations: tuple[str, ...]
    diff_summary: str
    retryable: bool = False


def _find_symlink_component(root: Path, candidate: Path) -> Path | None:
    """Return the first existing symlink component along ``candidate`` inside ``root``."""
    try:
        rel_parts = (
            candidate.relative_to(root).parts if candidate.is_absolute() else candidate.parts
        )
    except ValueError:
        return None
    cursor = root
    for part in rel_parts:
        cursor = cursor / part
        try:
            if cursor.is_symlink():
                return cursor
        except OSError:
            return cursor
    return None


def _path_policy_error(
    root: Path,
    resolved: Path,
    raw: str,
    *,
    protect_catalogs: bool,
) -> str | None:
    """Return a boundary violation string for protected segments, symlinks, or directories."""
    rel = resolved.relative_to(root)
    err: str | None = None
    if any(part.lower() in PROTECTED_PATH_SEGMENTS for part in Path(raw).parts):
        err = f"patch: protected repository metadata path blocked ({raw!r})"
    elif _find_symlink_component(root, Path(raw)) is not None:
        err = f"patch: symlink target blocked ({raw!r})"
    elif not rel.parts:
        err = "patch: target path requires a file inside workspace root"
    elif any(part.lower() in PROTECTED_PATH_SEGMENTS for part in rel.parts):
        err = f"patch: protected path segment blocked ({rel.as_posix()!r})"
    elif protect_catalogs and rel.parts[0].lower() == CATALOG_PATH_SEGMENT:
        err = f"patch: catalog mutations remain protected ({rel.as_posix()!r})"
    elif resolved.exists() and resolved.is_dir():
        err = f"patch: directory path blocked ({rel.as_posix()!r})"
    return err


def validate_patch_path(
    workspace_root: Path,
    candidate: str | Path,
    *,
    protect_catalogs: bool = True,
) -> tuple[Path | None, str | None, str | None]:
    """Verify ``candidate`` stays inside ``workspace_root`` and clear of ``.git/`` and symlinks."""
    raw = str(candidate)
    resolved, err = resolve_confined_path(workspace_root, raw, label="patch")
    if err is not None or resolved is None:
        return None, None, err or f"patch: invalid workspace path ({raw!r})"
    root = workspace_root.resolve()
    policy_err = _path_policy_error(root, resolved, raw, protect_catalogs=protect_catalogs)
    if policy_err is not None:
        return None, None, policy_err
    return resolved, resolved.relative_to(root).as_posix(), None


def _atomic_write_bytes(target: Path, payload: bytes) -> None:
    """Write ``payload`` to ``target`` atomically via a same-directory temporary file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(target.parent),
            prefix=".dogfood_tmp_",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except OSError:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def _collect_missing_parent_dirs(root: Path, resolved_targets: Sequence[Path]) -> tuple[Path, ...]:
    """List directories inside ``root`` that will be created for ``resolved_targets``."""
    missing: set[Path] = set()
    for target in resolved_targets:
        cursor = target.parent
        while cursor != root and cursor.is_relative_to(root):
            if not cursor.exists():
                missing.add(cursor)
            cursor = cursor.parent
    return tuple(sorted(missing, key=lambda p: (len(p.parts), p.as_posix())))


def _build_unified_diff_summary(
    snapshots: Sequence[FileSnapshot],
    rendered_contents: Sequence[str | None],
    max_chars: int,
) -> str:
    """Build a bounded, redacted unified diff string covering all applied patch operations."""
    chunks: list[str] = []
    for snap, after_text in zip(snapshots, rendered_contents, strict=True):
        before = (
            snap.original_bytes.decode("utf-8", errors="replace")
            if snap.existed and snap.original_bytes is not None
            else ""
        )
        after = after_text if after_text is not None else ""
        rendered = "".join(
            difflib.unified_diff(
                before.splitlines(keepends=True),
                after.splitlines(keepends=True),
                fromfile=f"a/{snap.relative_path}",
                tofile=f"b/{snap.relative_path}",
                n=2,
            )
        )
        if rendered:
            chunks.append(rendered)
    combined = "\n".join(chunks)
    if len(combined) > max_chars:
        combined = combined[: max(0, max_chars - 16)] + "\n...[truncated]"
    return str(redact_payload_values({"diff": combined}, redact_pii=True)["diff"])


def rollback_workspace_snapshot(snapshot: WorkspaceSnapshot | None) -> bool:
    """Restore every snapshotted file and remove empty directories created during patching."""
    if snapshot is None:
        return False
    for entry in snapshot.files:
        if entry.existed and entry.original_bytes is not None:
            _atomic_write_bytes(entry.resolved_path, entry.original_bytes)
        else:
            entry.resolved_path.unlink(missing_ok=True)
    for created_dir in reversed(snapshot.created_dirs):
        try:
            if created_dir.exists() and created_dir.is_dir():
                created_dir.rmdir()
        except OSError:
            continue
    return True


def _blocks_repeated_target(prior_actions: set[str], action: str) -> bool:
    """Allow a repeated path only when every operation on it is surgical ``replace``."""
    if not prior_actions:
        return False
    return not (action == "replace" and prior_actions == {"replace"})


def _duplicate_batch_retryable(violations: Sequence[str]) -> bool:
    """Return True when every batch violation is a duplicate path the drafter can repair."""
    return bool(violations) and all("duplicate target path" in item for item in violations)


def _validate_batch_targets(
    root: Path,
    operations: Sequence[PatchOperation],
    *,
    protect_catalogs: bool,
) -> tuple[list[tuple[PatchOperation, Path, str]], list[str]]:
    """Validate paths ahead of disk writes and allow ordered same-file replaces."""
    validated: list[tuple[PatchOperation, Path, str]] = []
    violations: list[str] = []
    actions_by_path: dict[str, set[str]] = {}
    for op in operations:
        resolved, rel_posix, err = validate_patch_path(
            root, op.path, protect_catalogs=protect_catalogs
        )
        if err is not None or resolved is None or rel_posix is None:
            violations.append(err or f"patch: invalid target ({op.path!r})")
            continue
        prior = actions_by_path.get(rel_posix, set())
        if _blocks_repeated_target(prior, op.action):
            violations.append(f"patch: duplicate target path in batch ({rel_posix!r})")
            continue
        actions_by_path.setdefault(rel_posix, set()).add(op.action)
        validated.append((op, resolved, rel_posix))
    return validated, violations


def _execute_validated_operations(
    rendered: Sequence[tuple[PatchOperation, Path, str, str | None]],
    workspace_snapshot: WorkspaceSnapshot,
) -> str | None:
    """Apply validated writes, replaces, and deletes atomically, rolling back on OS error."""
    try:
        for op, target, _rel, new_text in rendered:
            if op.action == "delete":
                target.unlink(missing_ok=True)
            elif new_text is not None:
                _atomic_write_bytes(target, new_text.encode("utf-8"))
    except OSError as exc:
        rollback_workspace_snapshot(workspace_snapshot)
        return f"patch: atomic write failed and rolled back ({type(exc).__name__})"
    return None


def _capture_workspace_snapshot(
    resolved_root: Path,
    rendered: Sequence[tuple[PatchOperation, Path, str, str | None]],
) -> WorkspaceSnapshot:
    """Capture original file bytes and missing parent directories ahead of patching."""
    snapshots = tuple(
        FileSnapshot(rel, tgt, tgt.exists(), tgt.read_bytes() if tgt.exists() else None)
        for _op, tgt, rel, _text in rendered
    )
    created_dirs = _collect_missing_parent_dirs(resolved_root, [t for _o, t, _r, _x in rendered])
    return WorkspaceSnapshot(resolved_root, snapshots, created_dirs)


def apply_patch_set(
    workspace_root: Path | str,
    operations: Sequence[PatchOperation | Mapping[str, Any]],
    *,
    protect_catalogs: bool = True,
    max_diff_chars: int = DEFAULT_MAX_DIFF_CHARS,
) -> PatchApplyResult:
    """Validate, snapshot, and atomically apply a workspace-confined patch set."""
    root = Path(workspace_root)
    if not root.exists() or not root.is_dir():
        msg = f"workspace_root: unavailable ({workspace_root})"
        return PatchApplyResult(False, (), None, (msg,), "")
    resolved_root = root.resolve()
    normalized, norm_errors = normalize_patch_operations(operations)
    if norm_errors:
        return PatchApplyResult(False, (), None, norm_errors, "")
    validated, path_errors = _validate_batch_targets(
        resolved_root, normalized, protect_catalogs=protect_catalogs
    )
    if path_errors:
        return PatchApplyResult(
            False,
            (),
            None,
            tuple(path_errors),
            "",
            retryable=_duplicate_batch_retryable(path_errors),
        )
    rendered, content_errors = resolve_batch_contents(validated)
    if content_errors:
        return PatchApplyResult(False, (), None, tuple(content_errors), "", retryable=True)
    workspace_snapshot = _capture_workspace_snapshot(resolved_root, rendered)
    apply_err = _execute_validated_operations(rendered, workspace_snapshot)
    if apply_err is not None:
        return PatchApplyResult(False, (), None, (apply_err,), "")
    diff_summary = _build_unified_diff_summary(
        workspace_snapshot.files, [text for _op, _t, _r, text in rendered], max_diff_chars
    )
    changed = tuple(rel for _op, _t, rel, _text in rendered)
    return PatchApplyResult(True, changed, workspace_snapshot, (), diff_summary)


__all__ = [
    "CATALOG_PATH_SEGMENT",
    "DEFAULT_MAX_DIFF_CHARS",
    "PROTECTED_PATH_SEGMENTS",
    "VALID_PATCH_ACTIONS",
    "FileSnapshot",
    "PatchApplyResult",
    "PatchOperation",
    "WorkspaceSnapshot",
    "apply_patch_set",
    "normalize_patch_operations",
    "render_replace_content",
    "resolve_batch_contents",
    "rollback_workspace_snapshot",
    "validate_patch_path",
]
