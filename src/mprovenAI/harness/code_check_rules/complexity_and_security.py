"""Cyclomatic complexity, module size ratchet, and static security scans."""

import ast
from collections.abc import Mapping, Sequence
from pathlib import Path

from mprovenAI.harness.catalog_hygiene_checks.shard_loader import load_catalog_payload

DEFAULT_MAX_FILE_LINES = 1000
UNSAFE_CALL_NAMES: frozenset[str] = frozenset({"eval", "exec"})


UNSAFE_ATTR_CALLS: frozenset[tuple[str, str]] = frozenset(
    {
        ("pickle", "load"),
        ("pickle", "loads"),
        ("marshal", "loads"),
        ("os", "system"),
        ("os", "popen"),
    }
)


def _function_complexity(node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """Compute standard McCabe cyclomatic complexity for one function AST node."""
    complexity = 1
    branch_types = (
        ast.If,
        ast.For,
        ast.AsyncFor,
        ast.While,
        ast.ExceptHandler,
        ast.IfExp,
        ast.match_case,
    )
    for child in ast.walk(node):
        if isinstance(child, branch_types):
            complexity += 1
        elif isinstance(child, ast.comprehension):
            complexity += 1 + len(child.ifs)
    return complexity


def complexity_cap_check(
    paths: Sequence[Path],
    *,
    max_complexity: int = 10,
) -> list[str]:
    """Return functions whose McCabe cyclomatic complexity exceeds ``max_complexity``."""
    violations: list[str] = []
    for py_file in paths:
        if not py_file.is_file() or py_file.suffix != ".py":
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                score = _function_complexity(node)
                if score > max_complexity:
                    violations.append(
                        f"{py_file.as_posix()}:{node.lineno} {node.name} "
                        f"complexity={score} > {max_complexity}"
                    )
    return violations


def _count_source_lines(path: Path) -> int:
    """Count source lines, treating a trailing newline as the end of the last line."""
    data = path.read_bytes()
    if not data:
        return 0
    newlines = data.count(b"\n")
    if data.endswith(b"\n"):
        return newlines
    return newlines + 1


def _relative_posix(path: Path, base_dir: Path) -> str:
    """Return a POSIX path relative to ``base_dir`` when the file lives under it."""
    try:
        return path.resolve().relative_to(base_dir.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _resolve_catalog_max_file_lines(base_dir: Path) -> int:
    """Resolve ``complexity_cap.max_file_lines`` from ``catalogs/gates.json`` when present."""
    doc, err = load_catalog_payload(base_dir / "catalogs" / "gates.json")
    if err is None and isinstance(doc, Mapping):
        for gate in doc.get("gates") or ():
            if isinstance(gate, Mapping) and gate.get("check_id") == "complexity_cap":
                raw = gate.get("max_file_lines")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return int(raw)
    return DEFAULT_MAX_FILE_LINES


def module_size_cap_check(
    paths: Sequence[Path],
    max_lines: int | None = None,
    *,
    base_dir: Path | None = None,
) -> list[str]:
    """Return modules whose source line count exceeds the unconditional ``max_lines`` cap."""
    root = (base_dir or Path(".")).resolve()
    effective_max = _resolve_catalog_max_file_lines(root) if max_lines is None else max_lines
    findings: list[str] = []
    for path in paths:
        if not path.is_file() or path.suffix != ".py":
            continue
        line_count = _count_source_lines(path)
        if line_count > effective_max:
            rel = _relative_posix(path, root)
            findings.append(f"{rel}: {line_count} lines exceeds max_file_lines {effective_max}")
    return findings


def _is_unsafe_call(node: ast.Call) -> str | None:
    """Return an issue label if an AST Call node uses an unsafe execution primitive."""
    if isinstance(node.func, ast.Name) and node.func.id in UNSAFE_CALL_NAMES:
        return f"unsafe call {node.func.id}()"
    if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
        pair = (node.func.value.id, node.func.attr)
        if pair in UNSAFE_ATTR_CALLS:
            return f"unsafe call {pair[0]}.{pair[1]}()"
        if pair == ("yaml", "load") and not any(kw.arg == "Loader" for kw in node.keywords):
            return "unsafe yaml.load() without explicit safe Loader"
        if pair[0] == "subprocess":
            for kw in node.keywords:
                if (
                    kw.arg == "shell"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value is True
                ):
                    return f"unsafe subprocess.{pair[1]}(shell=True)"
    return None


def static_security_scan(paths: Sequence[Path]) -> list[str]:
    """Inspect Python ASTs for unsafe dynamic execution, deserialization, or shell calls."""
    findings: list[str] = []
    for py_file in paths:
        if not py_file.is_file() or py_file.suffix != ".py":
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                issue = _is_unsafe_call(node)
                if issue is not None:
                    findings.append(f"{py_file.as_posix()}:{node.lineno} {issue}")
    return findings
