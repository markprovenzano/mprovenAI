"""AST deterministic gate flagging uncataloged static policy caps and splits in ``adapters/``."""

from __future__ import annotations

import ast
import re
from collections.abc import Sequence
from pathlib import Path

POLICY_CAP_NAME_RE = re.compile(
    r"(?:_CAP|_CEILING|_CONCURRENCY|_COOLDOWN_SECONDS|_TIMEOUT_SECONDS|_RPM|_RPD"
    r"|_SPLIT|_RATIO|_SHARE|_THRESHOLD|_LIMIT|_BUDGET_SECONDS|_PRIORITY)$"
    r"|(?:_RPM_|_RPD_)"
)
_STATIC_RATIO_SPLIT_RE = re.compile(r"^\d+/\d+(?:/\d+)*$")
_STATIC_PREFERENCE_LITERALS: frozenset[str] = frozenset(
    {"cloud_first", "local_first", "prefer_cloud", "prefer_local"}
)
SAFETY_INVARIANT_MARKER = "safety-invariant:"


def _relative_posix(path: Path, base_dir: Path) -> str:
    try:
        return path.resolve().relative_to(base_dir.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _is_numeric_literal(node: ast.AST | None) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, int | float) and not isinstance(node.value, bool)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.UAdd | ast.USub):
        return _is_numeric_literal(node.operand)
    return False


def _is_static_policy_string(node: ast.AST | None) -> bool:
    if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
        return False
    text = node.value.strip().lower()
    return bool(_STATIC_RATIO_SPLIT_RE.fullmatch(text) or text in _STATIC_PREFERENCE_LITERALS)


def _is_policy_literal(node: ast.AST | None) -> bool:
    return _is_numeric_literal(node) or _is_static_policy_string(node)


def _assignment_names(stmt: ast.stmt) -> tuple[list[str], ast.AST | None]:
    if isinstance(stmt, ast.Assign):
        names = [tgt.id for tgt in stmt.targets if isinstance(tgt, ast.Name)]
        return names, stmt.value
    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
        return [stmt.target.id], stmt.value
    return [], None


def _has_safety_invariant_marker(lines: Sequence[str], lineno: int) -> bool:
    idx = lineno - 1
    if 0 <= idx < len(lines) and SAFETY_INVARIANT_MARKER in lines[idx].lower():
        return True
    return bool(0 <= idx - 1 < len(lines) and SAFETY_INVARIANT_MARKER in lines[idx - 1].lower())


def _scan_module_policy_caps(rel: str, text: str, tree: ast.Module) -> list[str]:
    lines = text.splitlines()
    findings: list[str] = []
    for stmt in tree.body:
        names, val = _assignment_names(stmt)
        if not names or not _is_policy_literal(val):
            continue
        if _has_safety_invariant_marker(lines, stmt.lineno):
            continue
        for name in names:
            if name.isupper() and POLICY_CAP_NAME_RE.search(name):
                findings.append(
                    f"{rel}:{stmt.lineno} uncataloged static policy literal {name!r}; "
                    "derive from catalogs/telemetry or annotate with '# safety-invariant: <reason>'"
                )
    return findings


def uncataloged_policy_cap_check(
    paths: Sequence[Path],
    *,
    base_dir: Path | None = None,
) -> list[str]:
    """Flag uncataloged static policy caps, splits, ratios, and limits in ``adapters/``."""
    root = (base_dir or Path(".")).resolve()
    findings: list[str] = []
    for py_file in paths:
        if not py_file.is_file() or py_file.suffix != ".py":
            continue
        rel = _relative_posix(py_file, root)
        if not rel.startswith("adapters/"):
            continue
        try:
            text = py_file.read_text(encoding="utf-8")
            tree = ast.parse(text)
        except (OSError, SyntaxError) as exc:
            findings.append(f"{rel}: unable to parse ({exc})")
            continue
        findings.extend(_scan_module_policy_caps(rel, text, tree))
    return findings


__all__ = ["POLICY_CAP_NAME_RE", "SAFETY_INVARIANT_MARKER", "uncataloged_policy_cap_check"]
