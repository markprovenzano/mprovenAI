"""Deterministic code, security, boundary, dependency, and ADR checks.

Zero-dependency AST and pattern checks executed by ``mprovenAI.harness.run_gates``
for secret scanning, dependency hygiene, module boundaries, cyclomatic complexity,
static security analysis, and ADR presence enforcement.
"""

import ast
import os
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

SECRET_PATTERNS: tuple[tuple[str, str], ...] = (
    ("aws_access_key", r"\bAKIA[0-9A-Z]{16}\b"),
    ("github_pat", r"\bgh[pousr]_[A-Za-z0-9]{36}\b"),
    ("github_fine_grained_pat", r"\bgithub_pat_[A-Za-z0-9_]{22,}\b"),
    ("slack_token", r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
    ("google_api_key", r"\bAIza[0-9A-Za-z_-]{35}\b"),
    ("openai_api_key", r"\bsk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{20,}\b"),
    ("openai_legacy_api_key", r"\bsk-[A-Za-z0-9]{32,}\b"),
    ("anthropic_api_key", r"\bsk-ant-(?:api\d{2}|admin\d{2})-[A-Za-z0-9_-]{20,}\b"),
    ("xai_api_key", r"\bxai-[A-Za-z0-9_-]{24,}\b"),
    ("groq_api_key", r"\bgsk_[A-Za-z0-9]{24,}\b"),
    ("huggingface_token", r"\bhf_[A-Za-z0-9]{24,}\b"),
    ("private_key_block", r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
)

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

SKIP_SCAN_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
        "venv",
        "node_modules",
    }
)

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

REQUIRED_ADR_SECTIONS: tuple[str, ...] = (
    "## ADR Trigger Criteria Assessment",
    "## Context",
    "## Alternatives Considered",
    "## Consequences",
)

VALID_ADR_STATUSES: frozenset[str] = frozenset({"proposed", "accepted", "superseded", "deprecated"})
ADR_FILENAME_PATTERN = re.compile(r"^\d{4}-[a-z0-9-]+\.md$")
FIRST_PARTY_ROOTS: frozenset[str] = frozenset({"mprovenAI"})


def scan_text_for_secrets(text: str) -> list[str]:
    """Return matched secret pattern labels found in ``text``. Empty list means clean."""
    hits: list[str] = []
    for label, pattern in SECRET_PATTERNS:
        if re.search(pattern, text):
            hits.append(label)
    return hits


def _iter_scannable_files(base_dir: Path) -> list[Path]:
    """Return sorted repository text files excluding VCS and cache directories."""
    files: list[Path] = []
    for path in sorted(base_dir.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(base_dir).parts
        if any(part in SKIP_SCAN_DIRS for part in rel_parts):
            continue
        if path.suffix.lower() in {".pyc", ".pyo", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".whl"}:
            continue
        files.append(path)
    return files


def secret_scan_repository(base_dir: Path = Path(".")) -> list[str]:
    """Scan repository files for hardcoded secrets and invoke gitleaks when available."""
    findings: list[str] = []
    for path in _iter_scannable_files(base_dir):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        matched = scan_text_for_secrets(text)
        if matched:
            rel = path.relative_to(base_dir).as_posix()
            findings.append(f"{rel}: {matched}")

    gitleaks_bin = shutil.which("gitleaks")
    if gitleaks_bin is not None:
        proc = subprocess.run(
            [gitleaks_bin, "detect", "--no-git", "--redact", "--source", str(base_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()[:300]
            findings.append(f"gitleaks: exit={proc.returncode} {detail}")
    return findings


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


def module_boundary_check(base_dir: Path = Path(".")) -> list[str]:
    """Enforce layered package import boundaries across projection and harness modules."""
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
    return violations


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


def validate_adr_file(adr_path: Path) -> list[str]:
    """Validate one ADR markdown file for naming, status metadata, and required sections."""
    errors: list[str] = []
    if not ADR_FILENAME_PATTERN.fullmatch(adr_path.name):
        errors.append(f"{adr_path.name}: filename must match NNNN-slug.md")
    text = adr_path.read_text(encoding="utf-8")
    status_match = re.search(r"^- Status:\s*([A-Za-z]+)", text, re.MULTILINE)
    if not status_match or status_match.group(1).lower() not in VALID_ADR_STATUSES:
        errors.append(f"{adr_path.name}: missing valid '- Status:' metadata")
    for section in REQUIRED_ADR_SECTIONS:
        if section not in text:
            errors.append(f"{adr_path.name}: missing required section '{section}'")
    return errors


def adr_presence_check(payload: Mapping[str, Any]) -> bool:
    """Return True (hit) when all three ADR trigger criteria hold without an ``adr_ref``."""
    criteria = ("hard_to_reverse", "surprising_behavior", "real_tradeoff")
    triggered = all(bool(payload.get(key)) for key in criteria)
    adr_ref = payload.get("adr_ref")
    has_ref = isinstance(adr_ref, str) and bool(adr_ref.strip())
    return triggered and not has_ref


def _find_venv_python(base_dir: Path) -> Path | None:
    """Return the project-local .venv Python interpreter path when present."""
    for candidate in (
        base_dir / ".venv" / "Scripts" / "python.exe",
        base_dir / ".venv" / "bin" / "python",
    ):
        if candidate.is_file():
            return candidate
    return None


def _find_pre_commit(
    base_dir: Path,
    which_fn: Callable[[str], str | None],
) -> str | None:
    """Return a usable pre-commit executable path from .venv or PATH when present."""
    for candidate in (
        base_dir / ".venv" / "Scripts" / "pre-commit.exe",
        base_dir / ".venv" / "bin" / "pre-commit",
    ):
        if candidate.is_file():
            return str(candidate)
    return which_fn("pre-commit")


def _pythonpath_has_src(raw_pythonpath: str) -> bool:
    """Return True when PYTHONPATH includes the src package root."""
    entries = [item.strip().rstrip("/\\") for item in raw_pythonpath.split(os.pathsep)]
    return any(entry == "src" or entry.endswith(("/src", "\\src")) for entry in entries if entry)


def _is_within_dir(target_path: str, directory: Path) -> bool:
    """Return True when ``target_path`` sits inside ``directory`` without following symlinks."""
    target_abs = Path(os.path.abspath(target_path))
    dir_abs = Path(os.path.abspath(directory))
    try:
        target_abs.relative_to(dir_abs)
    except ValueError:
        return False
    return True


def dev_preflight_check(
    base_dir: Path = Path("."),
    *,
    env: Mapping[str, str] | None = None,
    executable: str | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> list[str]:
    """Verify local .venv, pre-commit, and required environment variables with clear guidance."""
    active_env = os.environ if env is None else env
    active_exe = sys.executable if executable is None else executable
    findings: list[str] = []

    venv_python = _find_venv_python(base_dir)
    if venv_python is None:
        findings.append(
            "project-local .venv missing: create with 'python -m venv .venv' and "
            "install dev tools via '.venv/Scripts/python.exe -m pip install -e . --group dev'"
        )
    elif not _is_within_dir(active_exe, base_dir / ".venv"):
        findings.append(
            f"active interpreter ({active_exe}) is outside .venv: "
            f"invoke '{venv_python}' for local checks"
        )

    if _find_pre_commit(base_dir, which_fn) is None:
        findings.append(
            "pre-commit executable unavailable: install dev dependencies into .venv via "
            "'pip install -e . --group dev'"
        )

    if active_env.get("PYTHONUTF8") != "1":
        findings.append("PYTHONUTF8=1 is unset: set PYTHONUTF8=1 for consistent UTF-8 reads")

    if not _pythonpath_has_src(active_env.get("PYTHONPATH", "")):
        findings.append(
            "PYTHONPATH omits 'src': set PYTHONPATH=src when running module checks locally"
        )

    return findings
