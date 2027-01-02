"""Workspace-confined read-only AST repo map and symbol-slicing wrappers.

Resolves every path strictly through ``resolve_confined_path``, rejects
``.git`` metadata, symlink traversal, and workspace escapes, reads UTF-8 Python
sources strictly read-only, delegates pure AST analysis to
``src/mprovenAI/projection/`` via ``mprovenAI.harness.ast_projection``, and
applies ``redact_payload_values`` alongside ``wrap_untrusted_output`` framing.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from adapters.sandbox_parts.injection import wrap_untrusted_output
from adapters.sandbox_parts.policy import resolve_confined_path
from mprovenAI.harness.ast_projection import (
    build_ast_repo_map,
    list_file_symbols,
    read_symbol,
    render_ast_repo_map,
)
from mprovenAI.harness.runtime_policy import redact_payload_values, redact_sensitive_text

AST_REPO_MAP_SOURCE = "workspace-ast-repo-map"
SYMBOL_READER_SOURCE = "workspace-symbol-reader"
_SKIP_DIRS: frozenset[str] = frozenset({".git", ".venv", "__pycache__", ".mypy_cache"})
_DEFAULT_MAX_FILES = 200
_DEFAULT_MAX_BYTES_PER_FILE = 65536
_DEFAULT_SYMBOL_MAX_BYTES = 131072


def _sensitive_path_violation(root: Path, candidate: str) -> str | None:
    """Reject ``.git`` metadata, parent escapes, and symlinks along ``candidate``."""
    raw = candidate.strip()
    if not raw:
        return "workspace path is required"
    parts = tuple(part for part in Path(raw).parts if part not in {"", "."})
    cursor = root.resolve()
    for part in parts:
        if part == "..":
            return "path stays outside the workspace root"
        if part == ".git":
            return "workspace metadata paths stay outside read-only AST inspection"
        cursor = cursor / part
        if cursor.is_symlink():
            return "symlink paths stay outside read-only AST inspection"
    return None


def _confine_python_file(root: Path, relative_path: str) -> tuple[Path | None, str | None]:
    resolved, err = resolve_confined_path(root, relative_path, label="relative_path")
    if err is not None or resolved is None:
        return None, err or "relative_path is required"
    if sensitive := _sensitive_path_violation(root, relative_path):
        return None, sensitive
    if not resolved.is_file():
        return None, f"relative_path names an existing file ({relative_path!r})"
    return resolved, None


def _read_utf8_prefix(path: Path, max_bytes: int) -> tuple[str | None, str | None]:
    cap = max(1, int(max_bytes))
    try:
        raw = path.read_bytes()[:cap]
    except OSError as exc:
        return None, f"unable to read file ({type(exc).__name__})"
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, "file contents require valid UTF-8 encoding"


def _blocked_receipt(source: str, detail: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "source": source,
        "status": "blocked",
        "passed": False,
        "violations": [detail[:240]],
        "wrapped_output": "",
        "catalogs_mutated": False,
    }
    payload.update(extra)
    return dict(redact_payload_values(payload, redact_pii=True))


def _walk_python_files(root: Path, max_files: int) -> list[Path]:
    resolved_root = root.resolve()
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(resolved_root):
        current = Path(dirpath)
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in _SKIP_DIRS
            and not name.startswith(".")
            and not (current / name).is_symlink()
        )
        try:
            rel_dir = current.resolve(strict=False).relative_to(resolved_root)
        except ValueError:
            continue
        if ".git" in rel_dir.parts:
            continue
        for name in sorted(filenames):
            if not name.endswith(".py"):
                continue
            path = current / name
            if path.is_symlink():
                continue
            found.append(path)
            if len(found) >= max_files:
                return found
    return found


def _collect_target_sources(
    root: Path,
    target_paths: Sequence[str],
    *,
    max_files: int,
    max_bytes_per_file: int,
) -> tuple[dict[str, str], list[str]]:
    resolved_root = root.resolve()
    sources: dict[str, str] = {}
    violations: list[str] = []
    if target_paths:
        for raw_rel in target_paths:
            resolved, err = _confine_python_file(resolved_root, str(raw_rel))
            if err is not None or resolved is None:
                violations.append(err or f"invalid path {raw_rel!r}")
                continue
            text, read_err = _read_utf8_prefix(resolved, max_bytes_per_file)
            if read_err is not None or text is None:
                violations.append(f"{raw_rel}: {read_err}")
                continue
            rel = resolved.resolve(strict=False).relative_to(resolved_root).as_posix()
            sources[rel] = text
        return sources, violations

    for py_file in _walk_python_files(resolved_root, max(1, int(max_files))):
        text, read_err = _read_utf8_prefix(py_file, max_bytes_per_file)
        if read_err is None and text is not None:
            rel = py_file.resolve(strict=False).relative_to(resolved_root).as_posix()
            sources[rel] = text
    return sources, violations


def build_workspace_ast_repo_map(  # noqa: PLR0913
    workspace_root: Path | str,
    *,
    target_paths: Sequence[str] = (),
    max_chars: int | None = None,
    focus_paths: Sequence[str] = (),
    focus_symbols: Sequence[str] = (),
    max_files: int = _DEFAULT_MAX_FILES,
    max_bytes_per_file: int = _DEFAULT_MAX_BYTES_PER_FILE,
) -> dict[str, Any]:
    """Read confined workspace Python files and return a redacted, wrapped AST repo map."""
    root = Path(workspace_root)
    if not root.exists() or not root.is_dir():
        return _blocked_receipt(AST_REPO_MAP_SOURCE, "workspace_root names an existing directory")
    sources, violations = _collect_target_sources(
        root, target_paths, max_files=max_files, max_bytes_per_file=max_bytes_per_file
    )
    if target_paths and violations and not sources:
        return _blocked_receipt(AST_REPO_MAP_SOURCE, "; ".join(violations))
    repo_map = build_ast_repo_map(
        sources,
        max_chars=max_chars,
        focus_paths=focus_paths,
        focus_symbols=focus_symbols,
    )
    redacted_map = dict(redact_payload_values(repo_map, redact_pii=True))
    rendered = redact_sensitive_text(render_ast_repo_map(redacted_map))
    wrapped = wrap_untrusted_output(rendered, source=AST_REPO_MAP_SOURCE)
    return dict(
        redact_payload_values(
            {
                "source": AST_REPO_MAP_SOURCE,
                "status": "ok" if not violations else "partial",
                "passed": not violations,
                "violations": violations,
                "repo_map": redacted_map,
                "rendered_map": rendered,
                "wrapped_output": str(wrapped.get("sanitized_text") or ""),
                "catalogs_mutated": False,
            },
            redact_pii=True,
        )
    )


def list_workspace_file_symbols(
    workspace_root: Path | str,
    relative_path: str,
    *,
    max_bytes: int = _DEFAULT_SYMBOL_MAX_BYTES,
) -> dict[str, Any]:
    """List AST symbols in one confined workspace Python file with redaction and framing."""
    root = Path(workspace_root)
    if not root.exists() or not root.is_dir():
        return _blocked_receipt(SYMBOL_READER_SOURCE, "workspace_root names an existing directory")
    resolved, err = _confine_python_file(root, relative_path)
    if err is not None or resolved is None:
        return _blocked_receipt(SYMBOL_READER_SOURCE, err or "relative_path is required")
    text, read_err = _read_utf8_prefix(resolved, max_bytes)
    if read_err is not None or text is None:
        return _blocked_receipt(SYMBOL_READER_SOURCE, read_err or "unable to read file")
    rel = resolved.resolve(strict=False).relative_to(root.resolve()).as_posix()
    symbols = list_file_symbols(text, path=rel)
    summary_lines = [
        f"{sym['symbol_kind']} {sym['qualified_name']}{sym['signature']} "
        f"[L{sym['start_line']}-L{sym['end_line']}]"
        for sym in symbols
    ]
    clean_text = redact_sensitive_text("\n".join(summary_lines))
    wrapped = wrap_untrusted_output(clean_text, source=SYMBOL_READER_SOURCE)
    return dict(
        redact_payload_values(
            {
                "source": SYMBOL_READER_SOURCE,
                "status": "ok",
                "passed": True,
                "relative_path": rel,
                "symbols": symbols,
                "violations": [],
                "wrapped_output": str(wrapped.get("sanitized_text") or ""),
                "catalogs_mutated": False,
            },
            redact_pii=True,
        )
    )


def read_workspace_symbol(  # noqa: PLR0913
    workspace_root: Path | str,
    relative_path: str,
    symbol_name: str,
    *,
    include_imports: bool = True,
    context_lines: int = 0,
    max_bytes: int = _DEFAULT_SYMBOL_MAX_BYTES,
) -> dict[str, Any]:
    """Read one surgical AST symbol slice from a confined workspace Python file."""
    root = Path(workspace_root)
    if not root.exists() or not root.is_dir():
        return _blocked_receipt(SYMBOL_READER_SOURCE, "workspace_root names an existing directory")
    resolved, err = _confine_python_file(root, relative_path)
    if err is not None or resolved is None:
        return _blocked_receipt(SYMBOL_READER_SOURCE, err or "relative_path is required")
    text, read_err = _read_utf8_prefix(resolved, max_bytes)
    if read_err is not None or text is None:
        return _blocked_receipt(SYMBOL_READER_SOURCE, read_err or "unable to read file")
    rel = resolved.resolve(strict=False).relative_to(root.resolve()).as_posix()
    sliced = read_symbol(
        text,
        symbol_name,
        path=rel,
        include_imports=include_imports,
        context_lines=context_lines,
    )
    redacted_slice = dict(redact_payload_values(sliced, redact_pii=True))
    blocks = [
        part
        for part in (redacted_slice.get("imports_block"), redacted_slice.get("snippet"))
        if isinstance(part, str) and part.strip()
    ]
    clean_text = redact_sensitive_text("\n\n".join(blocks))
    wrapped = wrap_untrusted_output(clean_text, source=SYMBOL_READER_SOURCE)
    found = bool(redacted_slice.get("found"))
    violations = [] if found else [str(redacted_slice.get("error") or "symbol absent")]
    return dict(
        redact_payload_values(
            {
                "source": SYMBOL_READER_SOURCE,
                "status": "ok" if found else "not_found",
                "passed": found,
                "relative_path": rel,
                "symbol": redacted_slice,
                "violations": violations,
                "wrapped_output": str(wrapped.get("sanitized_text") or ""),
                "catalogs_mutated": False,
            },
            redact_pii=True,
        )
    )


__all__ = [
    "AST_REPO_MAP_SOURCE",
    "SYMBOL_READER_SOURCE",
    "build_workspace_ast_repo_map",
    "list_workspace_file_symbols",
    "read_workspace_symbol",
]
