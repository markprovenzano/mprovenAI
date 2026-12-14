"""Workspace-confined atomic file patcher with snapshot rollback for dogfood runs.

Confines every write and delete strictly inside ``workspace_root`` via
``resolve_confined_path``, blocks ``.git/`` and symlink escapes ahead of any disk
mutation, snapshots original bytes, and restores clean state on failure or rollback.
"""

from __future__ import annotations

import difflib
import os
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.sandbox import resolve_confined_path
from mprovenAI.harness.runtime_policy import redact_payload_values

PROTECTED_PATH_SEGMENTS: frozenset[str] = frozenset({".git"})
CATALOG_PATH_SEGMENT = "catalogs"
VALID_PATCH_ACTIONS: frozenset[str] = frozenset({"write", "delete"})
DEFAULT_MAX_DIFF_CHARS = 8192


@dataclass(frozen=True)
class PatchOperation:
    """One normalized file write or delete operation within a candidate patch set."""

    path: str
    action: str = "write"
    content: str | None = None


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


def _normalize_single_operation(
    item: PatchOperation | Mapping[str, Any], index: int
) -> tuple[PatchOperation | None, str | None]:
    """Validate and normalize one patch entry into a ``PatchOperation``."""
    path_val: Any
    action_val: Any
    content_val: Any
    if isinstance(item, PatchOperation):
        path_val, action_val, content_val = item.path, item.action, item.content
    elif isinstance(item, Mapping):
        path_val = item.get("path")
        action_val = item.get("action", "write")
        content_val = item.get("content")
    else:
        return None, f"patches[{index}]: expected mapping or PatchOperation"
    if not isinstance(path_val, str) or not path_val.strip():
        return None, f"patches[{index}]: required non-empty string path"
    action = str(action_val).strip().lower()
    if action not in VALID_PATCH_ACTIONS:
        return None, f"patches[{index}]: action {action!r} outside {sorted(VALID_PATCH_ACTIONS)}"
    if action == "write" and not isinstance(content_val, str):
        return None, f"patches[{index}]: write action requires string content"
    return PatchOperation(path=path_val.strip(), action=action, content=content_val), None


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
    snapshots: Sequence[FileSnapshot], operations: Sequence[PatchOperation], max_chars: int
) -> str:
    """Build a bounded, redacted unified diff string covering all applied patch operations."""
    chunks: list[str] = []
    for snap, op in zip(snapshots, operations, strict=True):
        before = (
            snap.original_bytes.decode("utf-8", errors="replace")
            if snap.existed and snap.original_bytes is not None
            else ""
        )
        after = op.content if op.action == "write" and op.content is not None else ""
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


def _validate_batch_targets(
    root: Path,
    operations: Sequence[PatchOperation],
    *,
    protect_catalogs: bool,
) -> tuple[list[tuple[PatchOperation, Path, str]], list[str]]:
    """Validate every operation path ahead of touching disk and reject duplicate targets."""
    validated: list[tuple[PatchOperation, Path, str]] = []
    violations: list[str] = []
    seen: set[str] = set()
    for op in operations:
        resolved, rel_posix, err = validate_patch_path(
            root, op.path, protect_catalogs=protect_catalogs
        )
        if err is not None or resolved is None or rel_posix is None:
            violations.append(err or f"patch: invalid target ({op.path!r})")
            continue
        if rel_posix in seen:
            violations.append(f"patch: duplicate target path in batch ({rel_posix!r})")
            continue
        seen.add(rel_posix)
        validated.append((op, resolved, rel_posix))
    return validated, violations


def _execute_validated_operations(
    validated: Sequence[tuple[PatchOperation, Path, str]],
    workspace_snapshot: WorkspaceSnapshot,
) -> str | None:
    """Apply validated writes/deletes atomically, rolling back cleanly on OS error."""
    try:
        for op, target, _rel in validated:
            if op.action == "delete":
                target.unlink(missing_ok=True)
            elif op.content is not None:
                _atomic_write_bytes(target, op.content.encode("utf-8"))
    except OSError as exc:
        rollback_workspace_snapshot(workspace_snapshot)
        return f"patch: atomic write failed and rolled back ({type(exc).__name__})"
    return None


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
        return PatchApplyResult(False, (), None, tuple(path_errors), "")
    snapshots = tuple(
        FileSnapshot(rel, tgt, tgt.exists(), tgt.read_bytes() if tgt.exists() else None)
        for _op, tgt, rel in validated
    )
    created_dirs = _collect_missing_parent_dirs(resolved_root, [t for _o, t, _r in validated])
    workspace_snapshot = WorkspaceSnapshot(resolved_root, snapshots, created_dirs)
    apply_err = _execute_validated_operations(validated, workspace_snapshot)
    if apply_err is not None:
        return PatchApplyResult(False, (), None, (apply_err,), "")
    diff_summary = _build_unified_diff_summary(
        snapshots, [op for op, _t, _r in validated], max_diff_chars
    )
    changed = tuple(rel for _op, _t, rel in validated)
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
    "rollback_workspace_snapshot",
    "validate_patch_path",
]
