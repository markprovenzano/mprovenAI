"""Deterministic code, security, boundary, and dependency checks.

Zero-dependency AST and pattern checks executed by ``mprovenAI.harness.run_gates``
for secret scanning, dependency hygiene, module boundaries, cyclomatic complexity,
and static security analysis.
"""

import ast
import json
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
    ("nvidia_nim_api_key", r"\bnvapi-[A-Za-z0-9_-]{24,}\b"),
    ("huggingface_token", r"\bhf_[A-Za-z0-9]{24,}\b"),
    ("bearer_token", r"\bBearer\s+[A-Za-z0-9._-]{20,}\b"),
    ("private_key_block", r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
)

PII_PATTERNS: tuple[tuple[str, str], ...] = (
    ("email_address", r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    ("us_ssn", r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b"),
    (
        "us_phone_number",
        r"(?<!\d)(?:\+1[-.\s])?(?:\(\d{3}\)[-.\s]?|\d{3}[-.])\d{3}[-.]\d{4}(?!\d)",
    ),
)

SECRET_REF_PATTERN = re.compile(
    r"^secret://([a-z0-9][a-z0-9_-]*)/([a-z0-9][a-z0-9_.-]*)/([A-Za-z0-9][A-Za-z0-9_.-]*)$"
)

VALID_MODEL_ADAPTER_TYPES: frozenset[str] = frozenset(
    {
        "openai_compatible",
        "ollama",
        "litellm",
        "anthropic_native",
        "google_genai",
        "vllm",
        "local_subprocess",
    }
)

VALID_PRIVACY_TIERS: frozenset[str] = frozenset(
    {"local_only", "vpc_isolated", "cloud_zero_retention", "cloud_standard"}
)

LOCAL_ENDPOINT_REQUIRED_ADAPTERS: frozenset[str] = frozenset({"ollama", "vllm"})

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

FIRST_PARTY_ROOTS: frozenset[str] = frozenset({"mprovenAI"})


def scan_text_for_secrets(text: str) -> list[str]:
    """Return matched secret pattern labels found in ``text``. Empty list means clean."""
    hits: list[str] = []
    for label, pattern in SECRET_PATTERNS:
        if re.search(pattern, text):
            hits.append(label)
    return hits


def scan_text_for_pii(text: str) -> list[str]:
    """Return matched PII pattern labels found in ``text``. Empty list means clean."""
    hits: list[str] = []
    for label, pattern in PII_PATTERNS:
        if re.search(pattern, text):
            hits.append(label)
    return hits


def validate_secret_ref(secret_ref: Any) -> tuple[str | None, str | None]:
    """Validate an opaque ``secret://<adapter_id>/<scope>/<key_name>`` URI reference."""
    if not isinstance(secret_ref, str):
        return None, "secret_ref must be a string"
    cleaned = secret_ref.strip()
    if ".." in cleaned or cleaned != secret_ref:
        return None, f"secret_ref has invalid whitespace or traversal: {secret_ref!r}"
    match = SECRET_REF_PATTERN.fullmatch(cleaned)
    if match is None:
        return None, f"secret_ref must use secret://<adapter_id>/<scope>/<key>: {secret_ref!r}"
    return match.group(1), None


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


def _line_cap_issue(
    rel: str,
    line_count: int,
    max_lines: int,
    recorded_cap: int | None,
) -> str | None:
    """Return a size-ratchet finding for one module, or None when the file is within cap."""
    if recorded_cap is None:
        if line_count > max_lines:
            return f"{rel}: {line_count} lines exceeds max_file_lines {max_lines}"
        return None
    if line_count <= max_lines:
        return (
            f"{rel}: {line_count} lines is within max_file_lines {max_lines}; "
            "remove this path from grandfathered_line_caps so the ratchet only tightens"
        )
    if line_count > recorded_cap:
        return f"{rel}: {line_count} lines exceeds grandfathered cap {recorded_cap}"
    return None


def _missing_grandfather_issue(
    rel: str,
    recorded_cap: int,
    *,
    seen: set[str],
    base_dir: Path,
    max_lines: int,
) -> str | None:
    """Return a finding when a grandfathered path is absent or now within the line cap."""
    if rel in seen:
        return None
    target = base_dir / rel
    if not target.is_file():
        return (
            f"{rel}: grandfathered path is absent; "
            "remove it from grandfathered_line_caps so the ratchet only tightens"
        )
    return _line_cap_issue(rel, _count_source_lines(target), max_lines, recorded_cap)


def module_size_cap_check(
    paths: Sequence[Path],
    max_lines: int = 400,
    grandfathered_caps: Mapping[str, int] | None = None,
    *,
    base_dir: Path | None = None,
) -> list[str]:
    """Return size-ratchet findings for scoped Python modules.

    A file above ``max_lines`` passes only when ``grandfathered_caps`` records a cap
    at least as large as its current line count. Recorded paths that are absent or
    now within ``max_lines`` surface a finding so the recorded map only tightens.
    """
    root = (base_dir or Path(".")).resolve()
    caps = dict(grandfathered_caps or {})
    seen: set[str] = set()
    findings: list[str] = []
    for path in paths:
        if not path.is_file():
            continue
        if path.suffix != ".py":
            continue
        rel = _relative_posix(path, root)
        seen.add(rel)
        issue = _line_cap_issue(rel, _count_source_lines(path), max_lines, caps.get(rel))
        if issue is not None:
            findings.append(issue)
    for rel in sorted(caps):
        issue = _missing_grandfather_issue(
            rel,
            caps[rel],
            seen=seen,
            base_dir=root,
            max_lines=max_lines,
        )
        if issue is not None:
            findings.append(issue)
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


def _read_catalog_json(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Defensively read a JSON object catalog from disk."""
    if not path.is_file():
        return None, f"catalog file missing: {path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"malformed JSON ({path}): {exc}"
    if not isinstance(data, dict):
        return None, f"expected JSON object at root ({path})"
    return data, None


def _dfs_cycle_error(
    node: str,
    graph: Mapping[str, Sequence[str]],
    visiting: set[str],
    visited: set[str],
) -> str | None:
    """Return a cycle diagnostic when DFS from ``node`` encounters a back-edge."""
    visiting.add(node)
    for target in graph.get(node, ()):
        if target in visiting:
            return f"fallback_chain cycle detected involving {node!r} -> {target!r}"
        if target not in visited:
            nested = _dfs_cycle_error(target, graph, visiting, visited)
            if nested is not None:
                return nested
    visiting.remove(node)
    visited.add(node)
    return None


def _build_fallback_graph(
    models: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, list[str]], list[str]]:
    """Build a validated adjacency graph for model ``fallback_chain`` references."""
    known_ids = {
        str(entry["model_id"]).strip()
        for entry in models
        if isinstance(entry.get("model_id"), str) and str(entry["model_id"]).strip()
    }
    graph: dict[str, list[str]] = {}
    errors: list[str] = []
    for entry in models:
        model_id = str(entry.get("model_id", "")).strip()
        if not model_id:
            continue
        raw_chain = entry.get("fallback_chain", [])
        if not isinstance(raw_chain, list):
            errors.append(f"{model_id}: fallback_chain must be a list")
            continue
        cleaned_targets: list[str] = []
        for target in raw_chain:
            target_id = str(target).strip()
            if target_id not in known_ids:
                errors.append(f"{model_id}: unknown fallback_chain target {target_id!r}")
            else:
                cleaned_targets.append(target_id)
        graph[model_id] = cleaned_targets
    return graph, errors


def find_fallback_chain_issues(models: Sequence[Mapping[str, Any]]) -> list[str]:
    """Verify every model ``fallback_chain`` references known slots and stays acyclic."""
    graph, errors = _build_fallback_graph(models)
    visited: set[str] = set()
    for node in sorted(graph):
        if node in visited:
            continue
        cycle_err = _dfs_cycle_error(node, graph, set(), visited)
        if cycle_err is not None and cycle_err not in errors:
            errors.append(cycle_err)
    return errors


def _check_model_secret_ref(
    model_id: str,
    model: Mapping[str, Any],
    *,
    is_active: bool,
    privacy_tier: str,
    secret_adapters_by_id: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Verify ``secret_ref`` format, catalog membership, and active-slot readiness."""
    secret_ref = model.get("secret_ref")
    if secret_ref is None:
        if is_active and privacy_tier != "local_only":
            return [f"{model_id}: active non-local slot requires a secret:// reference"]
        return []

    adapter_id, ref_error = validate_secret_ref(secret_ref)
    if ref_error is not None or adapter_id is None:
        return [f"{model_id}: {ref_error}"]

    adapter_entry = secret_adapters_by_id.get(adapter_id)
    if adapter_entry is None:
        return [f"{model_id}: secret_ref adapter {adapter_id!r} absent from catalogs/secrets.json"]
    if is_active and adapter_entry.get("status") != "active":
        return [f"{model_id}: active slot references non-active secret adapter {adapter_id!r}"]
    return []


def _check_model_window_and_endpoint(
    model_id: str,
    model: Mapping[str, Any],
    *,
    is_active: bool,
    adapter_type: str,
) -> list[str]:
    """Verify token-window bounds and local endpoint readiness for one model entry."""
    errors: list[str] = []
    ctx_window = model.get("context_window")
    max_in = model.get("max_input_tokens")
    max_out = model.get("max_output_tokens")
    if (
        isinstance(ctx_window, int)
        and isinstance(max_in, int)
        and isinstance(max_out, int)
        and max_in + max_out > ctx_window
    ):
        errors.append(
            f"{model_id}: max_input_tokens ({max_in}) + max_output_tokens ({max_out}) "
            f"exceeds context_window ({ctx_window})"
        )
    endpoint = model.get("endpoint_url")
    if (
        is_active
        and adapter_type in LOCAL_ENDPOINT_REQUIRED_ADAPTERS
        and (not isinstance(endpoint, str) or not endpoint.strip())
    ):
        errors.append(f"{model_id}: active {adapter_type} slot requires endpoint_url")
    return errors


def _check_model_harness_privacy(
    model_id: str,
    model: Mapping[str, Any],
    *,
    privacy_tier: str,
    harness_privacy_by_type: Mapping[str, set[str]] | None,
) -> list[str]:
    """Verify active slots align with at least one harness profile privacy tier."""
    if not harness_privacy_by_type:
        return []
    allowed_types = model.get("allowed_harness_types")
    if not isinstance(allowed_types, list) or not allowed_types:
        return []
    permitted = any(
        privacy_tier in harness_privacy_by_type.get(str(ht).strip(), set()) for ht in allowed_types
    )
    if not permitted:
        return [
            f"{model_id}: privacy_tier {privacy_tier!r} incompatible with "
            f"allowed_harness_types {allowed_types}"
        ]
    return []


def check_model_slot_readiness(
    model: Mapping[str, Any],
    *,
    secret_adapters_by_id: Mapping[str, Mapping[str, Any]],
    harness_privacy_by_type: Mapping[str, set[str]] | None = None,
    require_active_readiness: bool = False,
) -> list[str]:
    """Validate adapter type, privacy tier, token bounds, and ``secret://`` readiness."""
    model_id = str(model.get("model_id", "")).strip() or "<missing_model_id>"
    is_active = require_active_readiness or model.get("status") == "active"
    adapter_type = str(model.get("adapter_type", "")).strip()
    privacy_tier = str(model.get("privacy_tier", "")).strip()

    errors: list[str] = []
    if adapter_type not in VALID_MODEL_ADAPTER_TYPES:
        errors.append(f"{model_id}: unsupported adapter_type {adapter_type!r}")
    if privacy_tier not in VALID_PRIVACY_TIERS:
        errors.append(f"{model_id}: unsupported privacy_tier {privacy_tier!r}")
    errors.extend(
        _check_model_window_and_endpoint(
            model_id,
            model,
            is_active=is_active,
            adapter_type=adapter_type,
        )
    )
    errors.extend(
        _check_model_secret_ref(
            model_id,
            model,
            is_active=is_active,
            privacy_tier=privacy_tier,
            secret_adapters_by_id=secret_adapters_by_id,
        )
    )
    if is_active and privacy_tier in VALID_PRIVACY_TIERS:
        errors.extend(
            _check_model_harness_privacy(
                model_id,
                model,
                privacy_tier=privacy_tier,
                harness_privacy_by_type=harness_privacy_by_type,
            )
        )
    return errors


def _check_redaction_catalog_readiness(
    telemetry_data: Mapping[str, Any],
    input_formats_data: Mapping[str, Any],
) -> list[str]:
    """Confirm active telemetry and input-format catalogs enable secret and PII redaction."""
    errors: list[str] = []
    for entry in telemetry_data.get("telemetry", []):
        if (
            isinstance(entry, Mapping)
            and entry.get("status") == "active"
            and entry.get("redact_pii") is not True
        ):
            tid = entry.get("telemetry_id", "unknown")
            errors.append(f"telemetry {tid!r}: active telemetry entry requires redact_pii=true")
    for entry in input_formats_data.get("input_formats", []):
        if (
            isinstance(entry, Mapping)
            and entry.get("status") == "active"
            and entry.get("redact_secrets") is not True
        ):
            fid = entry.get("format_id", "unknown")
            errors.append(
                f"input_format {fid!r}: active projection profile requires redact_secrets"
            )
    return errors


def _index_harness_privacy_tiers(harnesses_data: Mapping[str, Any]) -> dict[str, set[str]]:
    """Map each harness_type to the union of its allowed_privacy_tiers."""
    by_type: dict[str, set[str]] = {}
    for entry in harnesses_data.get("harnesses", []):
        if not isinstance(entry, Mapping):
            continue
        htype = str(entry.get("harness_type", "")).strip()
        tiers = entry.get("allowed_privacy_tiers", [])
        if htype and isinstance(tiers, list):
            by_type.setdefault(htype, set()).update(
                str(tier).strip() for tier in tiers if isinstance(tier, str)
            )
    return by_type


def model_activation_check(  # noqa: PLR0913
    base_dir: Path = Path("."),
    *,
    models_path: Path | None = None,
    secrets_path: Path | None = None,
    telemetry_path: Path | None = None,
    input_formats_path: Path | None = None,
    harnesses_path: Path | None = None,
) -> list[str]:
    """Verify model adapter readiness, acyclic fallbacks, secrets, and redaction compliance.

    Allows empty or all-planned model catalogs while enforcing readiness invariants
    for both planned and active model entries.
    """
    catalogs = {
        "models": models_path or (base_dir / "catalogs" / "models.json"),
        "secrets": secrets_path or (base_dir / "catalogs" / "secrets.json"),
        "telemetry": telemetry_path or (base_dir / "catalogs" / "telemetry.json"),
        "input_formats": input_formats_path or (base_dir / "catalogs" / "input_formats.json"),
        "harnesses": harnesses_path or (base_dir / "catalogs" / "harnesses.json"),
    }
    loaded: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for name, path in catalogs.items():
        data, err = _read_catalog_json(path)
        if err is not None or data is None:
            errors.append(err or f"unable to read {name} catalog")
        else:
            loaded[name] = data
    if errors:
        return errors

    models = loaded["models"].get("models")
    if not isinstance(models, list):
        return [f"{catalogs['models']}: missing or invalid 'models' array"]
    raw_adapters = loaded["secrets"].get("adapters", [])
    secret_adapters = {
        str(item["id"]).strip(): item
        for item in raw_adapters
        if isinstance(item, Mapping) and isinstance(item.get("id"), str) and item["id"].strip()
    }
    harness_privacy = _index_harness_privacy_tiers(loaded["harnesses"])

    errors.extend(find_fallback_chain_issues(models))
    for entry in models:
        if isinstance(entry, Mapping):
            errors.extend(
                check_model_slot_readiness(
                    entry,
                    secret_adapters_by_id=secret_adapters,
                    harness_privacy_by_type=harness_privacy,
                )
            )
    errors.extend(_check_redaction_catalog_readiness(loaded["telemetry"], loaded["input_formats"]))
    return errors
