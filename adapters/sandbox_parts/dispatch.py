"""Catalog-governed, workspace-confined tool dispatch for read, search, and test calls."""

from __future__ import annotations

import ast
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.sandbox_parts.catalog_policy import build_sandbox_policy_from_catalog
from adapters.sandbox_parts.injection import wrap_untrusted_output
from adapters.sandbox_parts.policy import resolve_confined_path
from adapters.sandbox_parts.runner import run_sandboxed_command
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import redact_sensitive_text

_READ_TOOL = "mcp-workspace-reader"
_SEARCH_TOOL = "workspace-text-search"
_COMMAND_TOOL = "sandboxed_command_runner"
_SKIP_DIRS = frozenset({".git", ".venv", "__pycache__"})
_MAX_BYTES = 16384
_MAX_FILES = 400
_MAX_MATCHES = 20


def _blocked(tool_id: str, detail: str, **extra: Any) -> dict[str, Any]:
    """Return one redacted blocked receipt."""
    payload: dict[str, Any] = {
        "tool_id": tool_id,
        "status": "blocked",
        "passed": False,
        "relative_path": "",
        "paths": [],
        "symbols": [],
        "query": "",
        "violations": [detail[:240]],
        "wrapped_output": "",
        "tests_passed": False,
    }
    payload.update(extra)
    return payload


def _active_entry(
    tool_id: str, tools_catalog: Mapping[str, Any] | None
) -> tuple[Mapping[str, Any] | None, str]:
    """Resolve one active catalog tool, or a short reason the call stays closed."""
    payload = tools_catalog
    if payload is None:
        loaded, err = load_catalog_payload(Path("catalogs/tools.json"))
        if err is not None or not isinstance(loaded, dict):
            return None, err or "tools catalog is unavailable"
        payload = loaded
    tools = payload.get("tools") if isinstance(payload, Mapping) else None
    if not isinstance(tools, list):
        return None, "tools catalog is unavailable"
    for entry in tools:
        if isinstance(entry, Mapping) and str(entry.get("tool_id") or "") == tool_id:
            if entry.get("status") == "active":
                return entry, ""
            return None, f"{tool_id} remains planned"
    return None, f"{tool_id} is absent from the tools catalog"


def _sensitive_violation(root: Path, requested: str) -> str | None:
    """Reject ``.git`` metadata and any symlink on the requested relative path."""
    parts = tuple(part for part in Path(requested).parts if part not in {"", "."})
    cursor = root.resolve()
    for part in parts:
        if part == "..":
            return "path stays outside the workspace root"
        if part == ".git":
            return "workspace metadata paths stay out of tool reads"
        cursor = cursor / part
        if cursor.is_symlink():
            return "symlink paths stay out of tool reads"
    return None


def _py_symbols(text: str) -> list[str]:
    """Return top-level function and class names from Python text."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    names: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.append(node.name)
    return names[:32]


def _read_text(path: Path, limit: int) -> str:
    """Read a bounded UTF-8 prefix from ``path``."""
    return path.read_bytes()[:limit].decode("utf-8", errors="replace")


def _ok_receipt(tool_id: str, text: str, fields: Mapping[str, Any]) -> dict[str, Any]:
    """Wrap redacted tool text and return one passing receipt."""
    clean = redact_sensitive_text(text)
    wrapped = wrap_untrusted_output(clean, source=tool_id)
    return {
        "tool_id": tool_id,
        "status": "ok",
        "passed": True,
        "relative_path": str(fields.get("relative_path") or ""),
        "paths": list(fields.get("paths") or []),
        "symbols": list(fields.get("symbols") or []),
        "query": str(fields.get("query") or ""),
        "violations": [],
        "wrapped_output": str(wrapped.get("sanitized_text") or ""),
        "tests_passed": False,
    }


def _byte_limit(raw: Any, fallback: int) -> int:
    """Return a positive integer byte cap."""
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        return fallback
    return min(raw, _MAX_BYTES)


def _read_file(root: Path, args: Mapping[str, Any]) -> dict[str, Any]:
    """Read one confined workspace file and record its symbols."""
    relative = str(args.get("relative_path") or "")
    resolved, err = resolve_confined_path(root, relative, label="relative_path")
    if err is not None or resolved is None:
        return _blocked(_READ_TOOL, err or "relative_path is required")
    sensitive = _sensitive_violation(root, relative)
    if sensitive is not None:
        return _blocked(_READ_TOOL, sensitive)
    if not resolved.is_file():
        return _blocked(_READ_TOOL, "relative_path names a workspace file")
    text = _read_text(resolved, _byte_limit(args.get("max_bytes"), _MAX_BYTES))
    rel = resolved.resolve(strict=False).relative_to(root.resolve()).as_posix()
    symbols = _py_symbols(text) if rel.endswith(".py") else []
    return _ok_receipt(
        _READ_TOOL, text, {"relative_path": rel, "paths": [rel], "symbols": symbols, "query": ""}
    )


def _iter_files(root: Path) -> list[Path]:
    """List workspace files while skipping metadata directories and symlinks."""
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        dirnames[:] = [
            name
            for name in dirnames
            if name not in _SKIP_DIRS and not (current / name).is_symlink()
        ]
        try:
            relative = current.resolve(strict=False).relative_to(root.resolve())
        except ValueError:
            continue
        if ".git" in relative.parts:
            continue
        for name in filenames:
            path = current / name
            if path.is_symlink():
                continue
            found.append(path)
            if len(found) >= _MAX_FILES:
                return found
    return found


def _search(root: Path, args: Mapping[str, Any]) -> dict[str, Any]:
    """Search workspace text for one query and wrap the matching excerpts."""
    query = str(args.get("query") or "").strip()
    if not query:
        return _blocked(_SEARCH_TOOL, "query is required")
    limit = _byte_limit(args.get("max_matches"), _MAX_MATCHES)
    matches: list[str] = []
    paths: list[str] = []
    for path in _iter_files(root):
        if len(matches) >= limit:
            break
        try:
            text = _read_text(path, _MAX_BYTES)
        except OSError:
            continue
        if query.casefold() not in text.casefold():
            continue
        rel = path.resolve(strict=False).relative_to(root.resolve()).as_posix()
        paths.append(rel)
        matches.append(f"{rel}: {query}")
    if not matches:
        return _blocked(_SEARCH_TOOL, "query matched zero workspace files", query=query)
    return _ok_receipt(_SEARCH_TOOL, "\n".join(matches), {"paths": paths, "query": query})


def _command(root: Path, args: Mapping[str, Any]) -> dict[str, Any]:
    """Run one allowlisted argv through the existing confined command runner."""
    argv = args.get("argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(item, str) for item in argv):
        return _blocked(_COMMAND_TOOL, "argv is a sequence of strings")
    allowed = args.get("allowed_executables")
    names = [str(item) for item in allowed] if isinstance(allowed, list) and allowed else [argv[0]]
    policy = build_sandbox_policy_from_catalog(root, allowed_executables=names)
    outcome = run_sandboxed_command([str(item) for item in argv], policy)
    passed = outcome.get("status") == "ok"
    text = str(outcome.get("stdout") or "")
    receipt = _ok_receipt(_COMMAND_TOOL, text, {"query": " ".join(str(item) for item in argv)})
    if not passed:
        receipt["status"] = "blocked"
        receipt["passed"] = False
        violations = outcome.get("policy_violations") or ["command stayed unconfirmed"]
        receipt["violations"] = list(violations)
    joined = " ".join(str(item) for item in argv).casefold()
    receipt["tests_passed"] = bool(passed and ("unittest" in joined or "pytest" in joined))
    return receipt


_HANDLERS = {
    _READ_TOOL: _read_file,
    _SEARCH_TOOL: _search,
    _COMMAND_TOOL: _command,
}


def dispatch_catalog_tool(
    tool_id: str,
    arguments: Mapping[str, Any] | None,
    workspace_root: Path | str,
    *,
    tools_catalog: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Dispatch one active catalog tool inside ``workspace_root`` and return a receipt."""
    clean_id = tool_id.strip()
    _entry, reason = _active_entry(clean_id, tools_catalog)
    if reason:
        return _blocked(clean_id or "tool", reason)
    handler = _HANDLERS.get(clean_id)
    if handler is None:
        return _blocked(clean_id, f"{clean_id} stays outside the stdlib workspace dispatcher")
    args = arguments if isinstance(arguments, Mapping) else {}
    return handler(Path(workspace_root), args)


__all__ = ["dispatch_catalog_tool"]
