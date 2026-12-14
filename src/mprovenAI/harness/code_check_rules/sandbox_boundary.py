"""Deterministic AST and catalog boundary check for sandbox adapter modules.

Inspects ``catalogs/tools/`` and ``adapters/sandbox*.py`` purely on disk via ``Path``
and ``ast`` while keeping ``src/mprovenAI/`` completely free of ``adapters/`` imports.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks.shard_loader import load_catalog_payload

SANDBOX_TOOL_ID = "sandboxed_command_runner"
_UNSAFE_DIRECT_CALLS: frozenset[str] = frozenset({"eval", "exec"})
_UNSAFE_ATTR_CALLS: frozenset[tuple[str, str]] = frozenset(
    {
        ("os", "system"),
        ("builtins", "eval"),
        ("builtins", "exec"),
    }
)


def _is_positive_number(value: Any) -> bool:
    """Return True when ``value`` is a positive int or float (excluding booleans)."""
    return isinstance(value, int | float) and not isinstance(value, bool) and value > 0


def _check_sandbox_tool_catalog(base_dir: Path) -> list[str]:
    """Verify active ``sandboxed_command_runner`` exists with positive timeout and output caps."""
    tools_path = base_dir / "catalogs" / "tools.json"
    data, err = load_catalog_payload(tools_path)
    if err is not None or data is None:
        return [err or f"unable to load tools catalog at {tools_path}"]

    raw_tools = data.get("tools")
    if not isinstance(raw_tools, list):
        return [f"{tools_path.as_posix()}: missing or invalid 'tools' array"]

    entry = next(
        (
            item
            for item in raw_tools
            if isinstance(item, Mapping) and str(item.get("tool_id", "")).strip() == SANDBOX_TOOL_ID
        ),
        None,
    )
    if entry is None:
        return [f"catalogs/tools: missing {SANDBOX_TOOL_ID!r} tool declaration"]

    violations: list[str] = []
    if entry.get("status") != "active":
        violations.append(
            f"catalogs/tools: {SANDBOX_TOOL_ID} status must be 'active' "
            f"(found {entry.get('status')!r})"
        )
    if not _is_positive_number(entry.get("timeout_ms")):
        violations.append(f"catalogs/tools: {SANDBOX_TOOL_ID} requires timeout_ms > 0")
    if not _is_positive_number(entry.get("return_truncation_limit")):
        violations.append(f"catalogs/tools: {SANDBOX_TOOL_ID} requires return_truncation_limit > 0")
    return violations


def _sandbox_ast_call_issue(node: ast.Call) -> str | None:
    """Return a boundary violation string when a sandbox AST call uses unsafe primitives."""
    if isinstance(node.func, ast.Name) and node.func.id in _UNSAFE_DIRECT_CALLS:
        return f"unsafe call {node.func.id}()"
    if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
        pair = (node.func.value.id, node.func.attr)
        if pair in _UNSAFE_ATTR_CALLS:
            return f"unsafe call {pair[0]}.{pair[1]}()"
    for kw in node.keywords:
        if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
            return "unsafe shell=True call in sandbox boundary"
    return None


def _collect_sandbox_python_files(base_dir: Path) -> tuple[list[Path], list[str]]:
    """Collect ``adapters/sandbox.py`` and ``adapters/sandbox_parts/*.py`` on disk."""
    files: list[Path] = []
    errors: list[str] = []
    facade = base_dir / "adapters" / "sandbox.py"
    if facade.is_file():
        files.append(facade)
    else:
        errors.append("adapters/sandbox.py: missing sandbox facade module")

    parts_dir = base_dir / "adapters" / "sandbox_parts"
    if parts_dir.is_dir():
        part_files = sorted(parts_dir.rglob("*.py"))
        if part_files:
            files.extend(part_files)
        else:
            errors.append("adapters/sandbox_parts: directory contains zero Python modules")
    else:
        errors.append("adapters/sandbox_parts: missing sandbox helpers directory")
    return files, errors


def sandbox_boundary_check(base_dir: Path = Path(".")) -> list[str]:
    """Verify cataloged sandbox bounds and confirm sandbox modules stay free of unsafe calls."""
    violations = _check_sandbox_tool_catalog(base_dir)
    sandbox_files, missing_errors = _collect_sandbox_python_files(base_dir)
    violations.extend(missing_errors)

    for py_file in sandbox_files:
        rel = py_file.relative_to(base_dir).as_posix()
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
        except (OSError, SyntaxError) as exc:
            violations.append(f"{rel}: unable to parse AST ({type(exc).__name__})")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                issue = _sandbox_ast_call_issue(node)
                if issue is not None:
                    violations.append(f"{rel}:{node.lineno} {issue}")
    return violations
