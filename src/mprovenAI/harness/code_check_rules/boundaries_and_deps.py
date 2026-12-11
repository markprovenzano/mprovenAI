"""Dependency lockfile checks and layered import boundary checks."""

import ast
import re
import sys
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

PROJECTION_RESTRICTED_STDLIB: frozenset[str] = frozenset(
    {
        "ctypes",
        "ftplib",
        "glob",
        "http",
        "io",
        "multiprocessing",
        "os",
        "pathlib",
        "shutil",
        "smtplib",
        "socket",
        "sqlite3",
        "ssl",
        "subprocess",
        "tempfile",
        "urllib",
    }
)


FIRST_PARTY_ROOTS: frozenset[str] = frozenset({"mprovenAI"})


def _extract_import_roots(tree: ast.AST) -> set[str]:
    """Extract top-level imported module names from a Python AST."""
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            roots.add(node.module.split(".")[0])
    return roots


def _package_parts_for_file(py_file: Path, src_root: Path) -> tuple[str, ...]:
    """Return dotted package parts for a Python module located beneath ``src_root``."""
    rel_parts = py_file.relative_to(src_root).with_suffix("").parts
    return rel_parts[:-1]


def _resolve_relative_imports(
    node: ast.ImportFrom,
    package_parts: tuple[str, ...],
) -> set[str]:
    """Resolve an AST relative ImportFrom node into full dotted module names."""
    ascend = node.level - 1
    if ascend > len(package_parts):
        target = node.module or ",".join(alias.name for alias in node.names)
        return {f"<relative-escape:{'.' * node.level}{target}>"}
    prefix = package_parts[: len(package_parts) - ascend]
    if node.module:
        return {".".join((*prefix, node.module))}
    return {".".join((*prefix, alias.name)) for alias in node.names}


def _extract_full_imports(
    tree: ast.AST,
    *,
    package_parts: tuple[str, ...] = (),
) -> set[str]:
    """Extract full module paths from absolute and relative imports in a Python AST."""
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                modules.update(_resolve_relative_imports(node, package_parts))
            elif node.module:
                modules.add(node.module)
    return modules


def _collect_string_specs(values: Any) -> list[str]:
    """Extract string dependency specifiers from a list."""
    if not isinstance(values, list):
        return []
    return [item for item in values if isinstance(item, str)]


def _declared_dependencies(pyproject: Mapping[str, Any]) -> set[str]:
    """Extract normalized package names declared in pyproject.toml dependencies."""
    project = pyproject.get("project", {})
    if not isinstance(project, Mapping):
        return set()
    raw_deps = _collect_string_specs(project.get("dependencies"))
    optional = project.get("optional-dependencies")
    if isinstance(optional, Mapping):
        for group in optional.values():
            raw_deps.extend(_collect_string_specs(group))
    names: set[str] = set()
    for spec in raw_deps:
        match = re.match(r"^[A-Za-z0-9_.-]+", spec.strip())
        if match:
            names.add(match.group(0).lower().replace("-", "_"))
    return names


def lockfile_and_dependency_check(base_dir: Path = Path(".")) -> list[str]:
    """Verify pyproject.toml metadata and confirm all src imports are stdlib or declared."""
    pyproject_path = base_dir / "pyproject.toml"
    if not pyproject_path.is_file():
        return [f"missing pyproject.toml at {pyproject_path}"]
    try:
        pyproject = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return [f"invalid pyproject.toml: {exc}"]

    errors: list[str] = []
    project = pyproject.get("project")
    if not isinstance(project, dict) or not project.get("name") or not project.get("version"):
        errors.append("pyproject.toml: missing [project] name or version")
    if "build-system" not in pyproject:
        errors.append("pyproject.toml: missing [build-system] section")

    declared = _declared_dependencies(pyproject)
    stdlib = set(sys.stdlib_module_names)
    allowed = stdlib | declared | FIRST_PARTY_ROOTS

    src_dir = base_dir / "src"
    if src_dir.is_dir():
        for py_file in sorted(src_dir.rglob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
            for root in sorted(_extract_import_roots(tree)):
                if root.lower().replace("-", "_") not in {name.lower() for name in allowed}:
                    rel = py_file.relative_to(base_dir).as_posix()
                    errors.append(f"{rel}: undeclared third-party import {root!r}")
    return errors


def _projection_import_violation(module: str) -> str | None:
    """Return a boundary violation label when a projection import crosses purity layers."""
    if module.startswith("<relative-escape:"):
        return f"restricted relative-escape import in projection {module!r}"
    root = module.split(".", maxsplit=1)[0]
    if (
        module.startswith("mprovenAI.harness")
        or root in {"harness", "skills", "adapters"}
        or module.startswith("mprovenAI.adapters")
    ):
        return f"forbidden projection import {module!r}"
    if root in PROJECTION_RESTRICTED_STDLIB:
        return f"restricted I/O or network stdlib import in projection {module!r}"
    return None


def _harness_import_violation(module: str) -> str | None:
    """Return a boundary violation label when a core harness import references adapters."""
    if module.startswith("<relative-escape:"):
        return f"restricted relative-escape import in core {module!r}"
    if module.split(".", maxsplit=1)[0] == "adapters" or module.startswith("mprovenAI.adapters"):
        return f"forbidden adapter import in core {module!r}"
    return None


def _scan_layer_imports(
    layer_dir: Path,
    src_root: Path,
    base_dir: Path,
    checker: Callable[[str], str | None],
) -> list[str]:
    """Scan Python modules under ``layer_dir`` using ``checker`` on resolved imports."""
    if not layer_dir.is_dir():
        return []
    violations: list[str] = []
    for py_file in sorted(layer_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        package_parts = _package_parts_for_file(py_file, src_root)
        rel = py_file.relative_to(base_dir).as_posix()
        for module in sorted(_extract_full_imports(tree, package_parts=package_parts)):
            issue = checker(module)
            if issue is not None:
                violations.append(f"{rel}: {issue}")
    return violations


def _adapter_import_violation(module: str) -> str | None:
    """Return a boundary violation label when an external adapter imports core projection."""
    if module.startswith("<relative-escape:"):
        return f"restricted relative-escape import in adapters {module!r}"
    if module.startswith("mprovenAI.projection"):
        return f"forbidden core projection import in adapters {module!r}"
    return None


def module_boundary_check(base_dir: Path = Path(".")) -> list[str]:
    """Enforce layered package import boundaries across projection, harness, and adapters."""
    src_root = base_dir / "src"
    violations = _scan_layer_imports(
        src_root / "mprovenAI" / "projection",
        src_root,
        base_dir,
        _projection_import_violation,
    )
    violations.extend(
        _scan_layer_imports(
            src_root / "mprovenAI" / "harness",
            src_root,
            base_dir,
            _harness_import_violation,
        )
    )
    violations.extend(
        _scan_layer_imports(
            base_dir / "adapters",
            base_dir,
            base_dir,
            _adapter_import_violation,
        )
    )
    return violations
