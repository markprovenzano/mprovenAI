"""Pure-stdlib AST non-increasing function-length ratchet across core and adapter modules."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks.shard_loader import load_catalog_payload

DEFAULT_SCAN_ROOTS: tuple[str, ...] = ("src", "adapters")
DEFAULT_MAX_FUNCTION_LINES = 60
_SKIP_DIR_NAMES: frozenset[str] = frozenset({"__pycache__", ".git", ".venv", ".mypy_cache"})


def _pos_int(value: Any, fallback: int) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return int(value)
    return fallback


def _str_tuple(raw: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        return default
    cleaned = tuple(str(item).strip() for item in raw if str(item).strip())
    return cleaned or default


def _load_gate_policy(base_dir: Path) -> Mapping[str, Any]:
    doc, err = load_catalog_payload(base_dir / "catalogs" / "gates.json")
    if err is not None or not isinstance(doc, Mapping):
        return {}
    for gate in doc.get("gates") or ():
        if (
            isinstance(gate, Mapping)
            and gate.get("check_id") == "function_length_ratchet_gate"
            and isinstance(gate.get("function_length_ratchet_policy"), Mapping)
        ):
            return gate["function_length_ratchet_policy"]
    return {}


def _walk_functions(
    node: ast.AST, rel_path: str, stack: list[str], lengths: dict[str, int]
) -> None:
    if isinstance(node, ast.ClassDef):
        stack.append(node.name)
        for child in node.body:
            _walk_functions(child, rel_path, stack, lengths)
        stack.pop()
        return
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        end_line = node.end_lineno if isinstance(node.end_lineno, int) else node.lineno
        span = max(1, end_line - node.lineno + 1)
        qname = ".".join((*stack, node.name))
        key = f"{rel_path}::{qname}"
        lengths[key] = max(lengths.get(key, 0), span)
        stack.append(node.name)
        for child in node.body:
            _walk_functions(child, rel_path, stack, lengths)
        stack.pop()
        return
    for subnode in ast.iter_child_nodes(node):
        _walk_functions(subnode, rel_path, stack, lengths)


def _iter_python_files(root: Path, scan_roots: Sequence[str]) -> list[Path]:
    files: list[Path] = []
    for rel_root in scan_roots:
        scan_dir = root / rel_root
        if not scan_dir.is_dir():
            continue
        for py_file in sorted(scan_dir.rglob("*.py")):
            if not py_file.is_file():
                continue
            rel_parts = py_file.relative_to(root).parts
            if any(part in _SKIP_DIR_NAMES or part.startswith(".") for part in rel_parts[:-1]):
                continue
            files.append(py_file)
    return files


def measure_function_lengths(
    base_dir: Path,
    scan_roots: Sequence[str] = DEFAULT_SCAN_ROOTS,
) -> tuple[dict[str, int], list[str]]:
    """Measure ``{posix_path::qualname: line_span}`` across Python modules under ``scan_roots``."""
    root = Path(base_dir).resolve()
    lengths: dict[str, int] = {}
    parse_errors: list[str] = []
    for py_file in _iter_python_files(root, scan_roots):
        rel = py_file.relative_to(root).as_posix()
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        except (OSError, SyntaxError) as exc:
            parse_errors.append(f"{rel}: unable to parse ({exc})")
            continue
        _walk_functions(tree, rel, [], lengths)
    return dict(sorted(lengths.items())), parse_errors


def _parse_ceilings(raw: Any) -> dict[str, int]:
    if not isinstance(raw, Mapping):
        return {}
    return {
        clean: int(cap)
        for key, cap in raw.items()
        if (clean := str(key).strip().replace("\\", "/"))
        and isinstance(cap, int)
        and not isinstance(cap, bool)
        and cap > 0
    }


def _validate_policy_bounds(
    max_lines: int, baseline_cap: int | None, ceilings: Mapping[str, int]
) -> list[str]:
    findings: list[str] = []
    if max_lines > DEFAULT_MAX_FUNCTION_LINES:
        findings.append(
            f"function_length_ratchet_policy: max_function_lines ({max_lines}) exceeds "
            f"locked ceiling {DEFAULT_MAX_FUNCTION_LINES}"
        )
    if baseline_cap is not None and len(ceilings) > baseline_cap:
        findings.append(
            f"function_length_ratchet_policy: {len(ceilings)} grandfathered entries exceeds "
            f"grandfathered_baseline_count {baseline_cap}"
        )
    findings.extend(
        f"{key}: grandfathered ceiling {cap} is at or below max_function_lines "
        f"{max_lines}; remove entry from ratchet baseline"
        for key, cap in sorted(ceilings.items())
        if cap <= max_lines
    )
    return findings


def _check_measured_spans(
    measured: Mapping[str, int], max_lines: int, ceilings: Mapping[str, int]
) -> list[str]:
    findings: list[str] = []
    for key, span in measured.items():
        if span <= max_lines:
            continue
        allowed = ceilings.get(key)
        if allowed is None:
            findings.append(
                f"{key}: {span} lines exceeds max_function_lines {max_lines}; "
                "extract cohesive helper functions"
            )
        elif span > allowed:
            findings.append(
                f"{key}: {span} lines exceeds grandfathered ratchet ceiling {allowed}; "
                "keep baselined functions non-increasing"
            )
    return findings


def function_length_ratchet_check(
    base_dir: Path = Path("."),
    *,
    policy: Mapping[str, Any] | None = None,
) -> list[str]:
    """Enforce ``max_function_lines <= 60`` with a non-increasing per-function ratchet map."""
    root = Path(base_dir)
    active = policy if isinstance(policy, Mapping) else _load_gate_policy(root)
    scan_roots = _str_tuple(active.get("scan_roots"), DEFAULT_SCAN_ROOTS)
    max_lines = _pos_int(active.get("max_function_lines"), DEFAULT_MAX_FUNCTION_LINES)
    ceilings = _parse_ceilings(active.get("grandfathered_function_ceilings"))
    raw_baseline = active.get("grandfathered_baseline_count")
    baseline_cap = (
        int(raw_baseline)
        if isinstance(raw_baseline, int)
        and not isinstance(raw_baseline, bool)
        and raw_baseline >= 0
        else None
    )
    measured, parse_errors = measure_function_lengths(root, scan_roots)
    return [
        *_validate_policy_bounds(max_lines, baseline_cap, ceilings),
        *parse_errors,
        *_check_measured_spans(measured, max_lines, ceilings),
    ]


__all__ = [
    "DEFAULT_MAX_FUNCTION_LINES",
    "DEFAULT_SCAN_ROOTS",
    "function_length_ratchet_check",
    "measure_function_lengths",
]
