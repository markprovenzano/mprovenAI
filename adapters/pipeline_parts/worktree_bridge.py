"""Isolated ephemeral Git worktree and sandboxed workspace bridge for bounded DAG nodes."""

from __future__ import annotations

import re
import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from adapters.sandbox import (
    SandboxPolicy,
    build_sandbox_policy_from_catalog,
    resolve_confined_path,
    run_sandboxed_command,
)
from mprovenAI.harness.loop.task_graph import normalize_write_path

_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9_-]+")
_SKIP_COPY_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        "ledger",
    }
)

GitWorktreeRunner = Callable[[Sequence[str], Path], tuple[int, str, str]]


@dataclass(frozen=True)
class EphemeralWorktree:
    """Handle for one isolated node workspace that cleans up unconditionally."""

    node_id: str
    worktree_path: Path
    workspace_mode: str
    base_workspace: Path


def _safe_slug(raw: str) -> str:
    slug = _SAFE_SLUG_RE.sub("-", str(raw or "node").strip()).strip("-")
    return (slug or "node")[:40]


def _default_git_runner(workspace_root: Path) -> GitWorktreeRunner:
    base_policy = build_sandbox_policy_from_catalog(workspace_root=workspace_root)
    allowed = tuple(dict.fromkeys((*base_policy.allowed_executables, "git")))
    git_policy: SandboxPolicy = replace(base_policy, allowed_executables=allowed)

    def _run(argv: Sequence[str], cwd: Path) -> tuple[int, str, str]:
        result = run_sandboxed_command(argv, git_policy, cwd=cwd)
        if str(result.get("status") or "") == "blocked":
            raw_v = result.get("violations")
            detail = "; ".join(str(v) for v in raw_v) if isinstance(raw_v, list) else "blocked"
            return 1, "", detail
        raw_code = result.get("exit_code")
        code = int(raw_code) if isinstance(raw_code, int) and not isinstance(raw_code, bool) else 1
        return code, str(result.get("stdout") or ""), str(result.get("stderr") or "")

    return _run


def _copy_isolated_workspace(base: Path, target: Path) -> None:
    def _ignore(_src: str, names: list[str]) -> set[str]:
        return {name for name in names if name in _SKIP_COPY_NAMES}

    shutil.copytree(base, target, dirs_exist_ok=True, ignore=_ignore)


def create_ephemeral_worktree(  # noqa: PLR0913
    workspace_root: Path | str,
    *,
    node_id: str,
    mode: str = "git_worktree_with_copy_fallback",
    temp_root: Path | str | None = None,
    git_runner: GitWorktreeRunner | None = None,
) -> EphemeralWorktree:
    """Provision an isolated Git worktree or ephemeral workspace copy for one DAG node."""
    base = Path(workspace_root).resolve()
    parent_dir = Path(temp_root).resolve() if temp_root is not None else None
    if parent_dir is not None:
        parent_dir.mkdir(parents=True, exist_ok=True)
    slug = _safe_slug(node_id)
    staging = Path(tempfile.mkdtemp(prefix=f"mproven_wt_{slug}_", dir=parent_dir)).resolve()
    target = staging / "worktree"
    if mode in {"git_worktree", "git_worktree_with_copy_fallback"} and (base / ".git").exists():
        runner = git_runner or _default_git_runner(base)
        code, _out, err = runner(("git", "worktree", "add", "--detach", str(target), "HEAD"), base)
        if code == 0 and target.is_dir():
            return EphemeralWorktree(
                node_id=node_id,
                worktree_path=target,
                workspace_mode="git_worktree",
                base_workspace=base,
            )
        if mode == "git_worktree":
            shutil.rmtree(staging, ignore_errors=True)
            raise RuntimeError(f"git worktree creation failed for {node_id}: {err.strip()}")
    target.mkdir(parents=True, exist_ok=True)
    _copy_isolated_workspace(base, target)
    return EphemeralWorktree(
        node_id=node_id,
        worktree_path=target,
        workspace_mode="ephemeral_copy",
        base_workspace=base,
    )


def cleanup_ephemeral_worktree(
    worktree: EphemeralWorktree,
    *,
    git_runner: GitWorktreeRunner | None = None,
) -> bool:
    """Remove an ephemeral worktree and its staging directory unconditionally."""
    if worktree.workspace_mode == "git_worktree":
        runner = git_runner or _default_git_runner(worktree.base_workspace)
        runner(
            ("git", "worktree", "remove", "--force", str(worktree.worktree_path)),
            worktree.base_workspace,
        )
        runner(("git", "worktree", "prune"), worktree.base_workspace)
    staging = worktree.worktree_path.parent
    shutil.rmtree(staging, ignore_errors=True)
    return not worktree.worktree_path.exists() and not staging.exists()


def _is_protected_path(rel_posix: str, *, allow_catalog_edits: bool) -> bool:
    if rel_posix == ".git" or rel_posix.startswith(".git/"):
        return True
    return (not allow_catalog_edits) and (
        rel_posix == "catalogs" or rel_posix.startswith("catalogs/")
    )


def _iter_workspace_files(root: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    if not root.is_dir():
        return files
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        parts = rel.split("/")
        if any(part in _SKIP_COPY_NAMES for part in parts):
            continue
        files[rel] = path
    return files


def _read_text_safe(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8")


def collect_worktree_file_deltas(
    base_workspace: Path,
    worktree_path: Path,
    allowed_write_paths: Sequence[str],
    *,
    allow_catalog_edits: bool = False,
) -> tuple[dict[str, str | None], list[str]]:
    """Diff an isolated worktree against ``base_workspace`` while enforcing path confinement."""
    base_files = _iter_workspace_files(base_workspace.resolve())
    wt_files = _iter_workspace_files(worktree_path.resolve())
    allowed = {
        clean
        for raw in allowed_write_paths
        if (clean := normalize_write_path(str(raw))) is not None
    }
    deltas: dict[str, str | None] = {}
    violations: list[str] = []
    for rel in sorted(set(base_files) | set(wt_files)):
        base_text = _read_text_safe(base_files[rel]) if rel in base_files else None
        wt_text = _read_text_safe(wt_files[rel]) if rel in wt_files else None
        if base_text == wt_text:
            continue
        norm = normalize_write_path(rel)
        if norm is None or _is_protected_path(norm, allow_catalog_edits=allow_catalog_edits):
            violations.append(f"protected_path:{rel}")
            continue
        if allowed and norm not in allowed:
            violations.append(f"undeclared_write:{norm}")
            continue
        _, wt_err = resolve_confined_path(worktree_path, norm, label="worktree_delta")
        _, base_err = resolve_confined_path(base_workspace, norm, label="workspace_delta")
        if wt_err is not None or base_err is not None:
            violations.append(f"confined_escape:{norm}")
            continue
        deltas[norm] = wt_text
    return deltas, violations


def _snapshot_targets(
    root: Path, paths: Sequence[str]
) -> tuple[dict[str, tuple[bool, bytes]], list[str]]:
    snapshots: dict[str, tuple[bool, bytes]] = {}
    violations: list[str] = []
    for rel in paths:
        resolved, err = resolve_confined_path(root, rel, label="merge_target")
        if err is not None or resolved is None:
            violations.append(err or f"invalid_target:{rel}")
            continue
        snapshots[rel] = (resolved.is_file(), resolved.read_bytes() if resolved.is_file() else b"")
    return snapshots, violations


def _restore_snapshots(root: Path, snapshots: Mapping[str, tuple[bool, bytes]]) -> None:
    for rel, (existed, raw) in snapshots.items():
        target = (root / rel).resolve()
        if existed:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
        elif target.is_file():
            target.unlink(missing_ok=True)


def apply_verified_deltas_atomic(
    workspace_root: Path | str,
    merged_files: Mapping[str, str | None],
    *,
    dry_run: bool = False,
    allow_catalog_edits: bool = False,
) -> dict[str, Any]:
    """Apply verified non-overlapping file deltas atomically with rollback on write failure."""
    root = Path(workspace_root).resolve()
    normalized: dict[str, str | None] = {}
    violations: list[str] = []
    for raw_path, content in sorted(merged_files.items()):
        clean = normalize_write_path(str(raw_path))
        if clean is None or _is_protected_path(clean, allow_catalog_edits=allow_catalog_edits):
            violations.append(f"protected_path:{raw_path}")
            continue
        normalized[clean] = content
    snapshots, path_errors = _snapshot_targets(root, list(normalized))
    violations.extend(path_errors)
    if violations:
        return {
            "applied": False,
            "dry_run": bool(dry_run),
            "touched_files": [],
            "violations": violations,
            "rolled_back": False,
        }
    if dry_run:
        return {
            "applied": False,
            "dry_run": True,
            "touched_files": sorted(normalized),
            "violations": [],
            "rolled_back": False,
        }
    try:
        for rel, content in normalized.items():
            target = (root / rel).resolve()
            if content is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
    except OSError as exc:
        _restore_snapshots(root, snapshots)
        return {
            "applied": False,
            "dry_run": False,
            "touched_files": [],
            "violations": [f"write_error:{type(exc).__name__}"],
            "rolled_back": True,
        }
    return {
        "applied": True,
        "dry_run": False,
        "touched_files": sorted(normalized),
        "violations": [],
        "rolled_back": False,
    }


__all__ = [
    "EphemeralWorktree",
    "GitWorktreeRunner",
    "apply_verified_deltas_atomic",
    "cleanup_ephemeral_worktree",
    "collect_worktree_file_deltas",
    "create_ephemeral_worktree",
]
