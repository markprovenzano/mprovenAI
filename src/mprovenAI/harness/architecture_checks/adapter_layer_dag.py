"""Pure-stdlib AST adapter layer DAG, cycle detector, and PLC0415 lazy-import ratchet."""

from __future__ import annotations

import ast
import io
import re
import tokenize
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks.shard_loader import load_catalog_payload

DEFAULT_ADAPTER_ROOT = "adapters"
DEFAULT_PLC0415_ROOTS: tuple[str, ...] = ("src", "adapters")
DEFAULT_SKIP_FILES: tuple[str, ...] = ("adapters/__init__.py",)
_TOP_LEVEL_PARTS = 2
_SKIP_DIR_NAMES: frozenset[str] = frozenset({"__pycache__", ".git", ".venv", ".mypy_cache"})
_PLC0415_COMMENT_RE = re.compile(r"#\s*noqa\b[^\n]*\bPLC0415\b")


def _load_gate_policy(base_dir: Path) -> Mapping[str, Any]:
    doc, err = load_catalog_payload(base_dir / "catalogs" / "gates.json")
    if err is not None or not isinstance(doc, Mapping):
        return {}
    for gate in doc.get("gates") or ():
        if (
            isinstance(gate, Mapping)
            and gate.get("check_id") == "adapter_layer_dag_gate"
            and isinstance(gate.get("adapter_layer_dag_policy"), Mapping)
        ):
            return gate["adapter_layer_dag_policy"]
    return {}


def _str_tuple(raw: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        return default
    cleaned = tuple(str(item).strip().replace("\\", "/") for item in raw if str(item).strip())
    return cleaned or default


def _nonneg_int(raw: Any, fallback: int) -> int:
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return int(raw)
    return fallback


def _iter_py_files(root: Path, scan_roots: Sequence[str]) -> list[Path]:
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


def _package_name(rel_parts: tuple[str, ...]) -> str:
    if len(rel_parts) <= _TOP_LEVEL_PARTS:
        return rel_parts[-1].removesuffix(".py")
    return rel_parts[1]


def _is_type_checking_guard(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _resolve_relative_target_pkgs(
    node: ast.ImportFrom,
    rel_parts: tuple[str, ...],
    adapter_prefix: str,
    src_pkg: str,
) -> set[str]:
    pkg_parts = rel_parts[:-1]
    ascend = int(node.level) - 1
    if ascend > len(pkg_parts):
        return set()
    base = pkg_parts[: len(pkg_parts) - ascend]
    found: set[str] = set()
    if node.module:
        full_parts = (*base, *node.module.split("."))
        if (
            len(full_parts) >= _TOP_LEVEL_PARTS
            and full_parts[0] == adapter_prefix
            and (dst := full_parts[1])
            and dst != src_pkg
        ):
            found.add(dst)
        return found
    for alias in node.names:
        full_parts = (*base, *alias.name.split("."))
        if (
            len(full_parts) >= _TOP_LEVEL_PARTS
            and full_parts[0] == adapter_prefix
            and (dst := full_parts[1])
            and dst != src_pkg
        ):
            found.add(dst)
    return found


def _extract_absolute_from_targets(
    node: ast.ImportFrom,
    adapter_prefix: str,
    src_pkg: str,
    targets: set[str],
) -> None:
    prefix = f"{adapter_prefix}."
    mod = node.module or ""
    if mod.startswith(prefix):
        if (dst := mod.split(".", 2)[1]) and dst != src_pkg:
            targets.add(dst)
    elif mod == adapter_prefix:
        targets.update(a.name for a in node.names if a.name and a.name != src_pkg)


def _extract_import_targets(
    node: ast.Import | ast.ImportFrom,
    adapter_prefix: str,
    src_pkg: str,
    targets: set[str],
    rel_parts: tuple[str, ...] = (),
) -> None:
    prefix = f"{adapter_prefix}."
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.name.startswith(prefix) and (dst := alias.name.split(".", 2)[1]) != src_pkg:
                targets.add(dst)
        return
    if node.level != 0:
        if rel_parts:
            targets.update(_resolve_relative_target_pkgs(node, rel_parts, adapter_prefix, src_pkg))
        return
    _extract_absolute_from_targets(node, adapter_prefix, src_pkg, targets)


def _collect_runtime_imports(
    node: ast.AST,
    adapter_prefix: str,
    src_pkg: str,
    targets: set[str],
    rel_parts: tuple[str, ...] = (),
) -> None:
    if isinstance(node, ast.If) and _is_type_checking_guard(node):
        for stmt in node.orelse:
            _collect_runtime_imports(stmt, adapter_prefix, src_pkg, targets, rel_parts)
        return
    if isinstance(node, ast.Import | ast.ImportFrom):
        _extract_import_targets(node, adapter_prefix, src_pkg, targets, rel_parts)
        return
    for child in ast.iter_child_nodes(node):
        _collect_runtime_imports(child, adapter_prefix, src_pkg, targets, rel_parts)


def _pop_scc_component(stack: list[str], on_stack: set[str], root: str) -> list[str]:
    component: list[str] = []
    while True:
        member = stack.pop()
        on_stack.remove(member)
        component.append(member)
        if member == root:
            return component


def _tarjan_cycles(edges: Mapping[tuple[str, str], Sequence[str]]) -> list[list[str]]:
    adj: dict[str, set[str]] = defaultdict(set)
    nodes: set[str] = set()
    for src, dst in edges:
        if src != dst:
            adj[src].add(dst)
            nodes.update((src, dst))

    index_counter = [0]
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    cycles: list[list[str]] = []

    def strongconnect(node: str) -> None:
        indices[node] = lowlink[node] = index_counter[0]
        index_counter[0] += 1
        stack.append(node)
        on_stack.add(node)
        for neighbor in sorted(adj.get(node, ())):
            if neighbor not in indices:
                strongconnect(neighbor)
                lowlink[node] = min(lowlink[node], lowlink[neighbor])
            elif neighbor in on_stack:
                lowlink[node] = min(lowlink[node], indices[neighbor])
        if lowlink[node] == indices[node]:
            component = _pop_scc_component(stack, on_stack, node)
            if len(component) > 1:
                cycles.append(sorted(component))

    for node in sorted(nodes):
        if node not in indices:
            strongconnect(node)
    return sorted(cycles)


def analyze_adapter_import_graph(
    base_dir: Path,
    *,
    adapter_root: str = DEFAULT_ADAPTER_ROOT,
    skip_files: Sequence[str] = DEFAULT_SKIP_FILES,
) -> dict[str, Any]:
    """Build inter-package edge map and Tarjan strongly connected components under ``adapters/``."""
    root = Path(base_dir).resolve()
    skip_set = {item.replace("\\", "/") for item in skip_files}
    packages: set[str] = set()
    edges: dict[tuple[str, str], set[str]] = defaultdict(set)
    parse_errors: list[str] = []
    for py_file in _iter_py_files(root, (adapter_root,)):
        rel = py_file.relative_to(root).as_posix()
        if rel in skip_set:
            continue
        rel_parts = py_file.relative_to(root).parts
        src_pkg = _package_name(rel_parts)
        packages.add(src_pkg)
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        except (OSError, SyntaxError) as exc:
            parse_errors.append(f"{rel}: unable to parse ({exc})")
            continue
        targets: set[str] = set()
        _collect_runtime_imports(tree, adapter_root, src_pkg, targets, rel_parts)
        for dst in targets:
            edges[(src_pkg, dst)].add(rel)
    sorted_edges = {pair: sorted(files) for pair, files in sorted(edges.items())}
    return {
        "packages": sorted(packages),
        "edges": sorted_edges,
        "cycles": _tarjan_cycles(sorted_edges),
        "parse_errors": parse_errors,
    }


def count_plc0415_lazy_imports(
    base_dir: Path,
    scan_roots: Sequence[str] = DEFAULT_PLC0415_ROOTS,
) -> tuple[int, list[str]]:
    """Count real Python ``# noqa: ... PLC0415`` comments across ``scan_roots`` via tokenize."""
    root = Path(base_dir).resolve()
    hits: list[str] = []
    for py_file in _iter_py_files(root, scan_roots):
        rel = py_file.relative_to(root).as_posix()
        try:
            source = py_file.read_text(encoding="utf-8")
            tokens = tokenize.generate_tokens(io.StringIO(source).readline)
            for tok in tokens:
                if tok.type == tokenize.COMMENT and _PLC0415_COMMENT_RE.search(tok.string):
                    hits.append(f"{rel}:{tok.start[0]}")
        except (OSError, tokenize.TokenError):
            continue
    return len(hits), hits


def _parse_int_map(raw: Any) -> dict[str, int]:
    if not isinstance(raw, Mapping):
        return {}
    return {
        clean: int(val)
        for key, val in raw.items()
        if (clean := str(key).strip())
        and isinstance(val, int)
        and not isinstance(val, bool)
        and val >= 0
    }


def _check_layer_ordering(
    packages: Sequence[str],
    edges: Mapping[tuple[str, str], Sequence[str]],
    layers: Mapping[str, int],
    legacy_edges: Mapping[str, int],
) -> list[str]:
    findings: list[str] = []
    for pkg in packages:
        if pkg not in layers:
            findings.append(
                f"adapter_layer_dag_gate: package {pkg!r} lacks a layer assignment in "
                "adapter_layer_dag_policy.package_layers"
            )
    for (src, dst), files in edges.items():
        if src not in layers or dst not in layers:
            continue
        if layers[src] < layers[dst]:
            edge_key = f"{src}->{dst}"
            allowed = legacy_edges.get(edge_key)
            if allowed is None:
                findings.append(
                    f"upward adapter import {edge_key} (L{layers[src]} -> L{layers[dst]}) "
                    f"in {files}; keep dependencies one-way downward"
                )
            elif len(files) > allowed:
                findings.append(
                    f"legacy upward edge {edge_key} grew to {len(files)} files "
                    f"(ratchet ceiling {allowed}): {files}"
                )
    return findings


def _check_cycles(
    cycles: Sequence[Sequence[str]],
    max_components: int,
    allowed_members: set[str],
) -> list[str]:
    findings: list[str] = []
    if len(cycles) > max_components:
        findings.append(
            f"adapter import cycles: {len(cycles)} strongly connected component(s) exceeds "
            f"ratchet ceiling {max_components}: {list(cycles)}"
        )
    all_members = {member for comp in cycles for member in comp}
    new_members = sorted(all_members - allowed_members)
    if new_members:
        findings.append(
            f"new adapter package(s) entered an import cycle: {new_members} (cycles={list(cycles)})"
        )
    if len(all_members) > len(allowed_members):
        findings.append(
            f"adapter import cycle member count {len(all_members)} exceeds ratchet ceiling "
            f"{len(allowed_members)}"
        )
    return findings


def adapter_layer_dag_check(
    base_dir: Path = Path("."),
    *,
    policy: Mapping[str, Any] | None = None,
) -> list[str]:
    """Enforce one-way adapter layer DAG, cycle ratchet, and PLC0415 lazy-import ceiling."""
    root = Path(base_dir)
    active = policy if isinstance(policy, Mapping) else _load_gate_policy(root)
    adapter_root = str(active.get("adapter_root") or DEFAULT_ADAPTER_ROOT).strip()
    skip_files = _str_tuple(active.get("skip_files"), DEFAULT_SKIP_FILES)
    layers = _parse_int_map(active.get("package_layers"))
    legacy_edges = _parse_int_map(active.get("legacy_allowed_edges"))
    max_cycles = _nonneg_int(active.get("max_cycle_components"), 0)
    raw_members = active.get("legacy_allowed_cycle_members")
    allowed_members = (
        {str(item).strip() for item in raw_members if str(item).strip()}
        if isinstance(raw_members, list)
        else set()
    )
    plc_roots = _str_tuple(active.get("plc0415_scan_roots"), DEFAULT_PLC0415_ROOTS)
    max_plc = _nonneg_int(active.get("max_plc0415_count"), 0)

    graph = analyze_adapter_import_graph(root, adapter_root=adapter_root, skip_files=skip_files)
    findings = list(graph["parse_errors"])
    findings.extend(_check_layer_ordering(graph["packages"], graph["edges"], layers, legacy_edges))
    findings.extend(_check_cycles(graph["cycles"], max_cycles, allowed_members))
    plc_count, _hits = count_plc0415_lazy_imports(root, plc_roots)
    if plc_count > max_plc:
        findings.append(
            f"PLC0415 lazy-import count {plc_count} exceeds non-increasing ratchet ceiling "
            f"{max_plc}; resolve circular dependencies at module boundaries"
        )
    return findings


__all__ = [
    "DEFAULT_ADAPTER_ROOT",
    "DEFAULT_PLC0415_ROOTS",
    "DEFAULT_SKIP_FILES",
    "adapter_layer_dag_check",
    "analyze_adapter_import_graph",
    "count_plc0415_lazy_imports",
]
