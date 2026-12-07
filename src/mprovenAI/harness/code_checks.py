"""Deterministic code, security, boundary, dependency, and ADR checks.

Zero-dependency AST and pattern checks executed by ``mprovenAI.harness.run_gates``
for secret scanning, dependency hygiene, module boundaries, cyclomatic complexity,
static security analysis, and ADR presence enforcement.
"""

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.validate import load_schema, validate_payload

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

REQUIRED_ADR_SECTIONS: tuple[str, ...] = (
    "## ADR Trigger Criteria Assessment",
    "## Context",
    "## Alternatives Considered",
    "## Consequences",
)

VALID_ADR_STATUSES: frozenset[str] = frozenset(
    {"proposed", "deferred", "accepted", "superseded", "deprecated"}
)
ADR_FILENAME_PATTERN = re.compile(r"^\d{4}-[a-z0-9-]+\.md$")
ADRS_CATALOG_PATH = Path("catalogs/adrs.json")
ROADMAP_CATALOG_PATH = Path("catalogs/roadmap.json")
ROADMAP_COMPLETED_CATALOG_PATH = Path("catalogs/roadmap_completed.json")
FIRST_PARTY_ROOTS: frozenset[str] = frozenset({"mprovenAI"})
VALID_ADR_OPTION_RESOLUTION_MODES: frozenset[str] = frozenset(
    {"catalog_all", "catalog_active", "catalog_eligible", "explicit_list"}
)
INELIGIBLE_ONBOARDING_STATUSES: frozenset[str] = frozenset({"draft", "quarantined", "retired"})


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


def extract_adr_status(adr_path: Path) -> str | None:
    """Return the normalized status token from an ADR file's ``- Status:`` metadata line."""
    if not adr_path.is_file():
        return None
    text = adr_path.read_text(encoding="utf-8")
    status_match = re.search(r"^- Status:\s*([A-Za-z]+)", text, re.MULTILINE)
    if not status_match:
        return None
    status = status_match.group(1).lower()
    return status if status in VALID_ADR_STATUSES else None


def validate_adr_file(adr_path: Path) -> list[str]:
    """Validate one ADR markdown file for naming, status metadata, and required sections."""
    errors: list[str] = []
    if not ADR_FILENAME_PATTERN.fullmatch(adr_path.name):
        errors.append(f"{adr_path.name}: filename must match NNNN-slug.md")
    text = adr_path.read_text(encoding="utf-8")
    if extract_adr_status(adr_path) is None:
        errors.append(f"{adr_path.name}: missing valid '- Status:' metadata")
    for section in REQUIRED_ADR_SECTIONS:
        if section not in text:
            errors.append(f"{adr_path.name}: missing required section '{section}'")
    return errors


def load_adrs_catalog(
    path: Path = ADRS_CATALOG_PATH,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Defensively load ADR catalog entries from ``catalogs/adrs.json``."""
    data, err = _read_catalog_json(path)
    if err is not None or data is None:
        return [], [err or f"unable to read {path}"]
    raw_adrs = data.get("adrs")
    if not isinstance(raw_adrs, list):
        return [], [f"{path}: missing or invalid 'adrs' array"]
    entries: list[dict[str, Any]] = []
    errors: list[str] = []
    for index, item in enumerate(raw_adrs):
        if not isinstance(item, dict) or not isinstance(item.get("adr_id"), str):
            errors.append(f"{path}: adrs[{index}] missing valid adr_id")
            continue
        entries.append(item)
    return entries, errors


def _extract_catalog_option_ids(
    entries: Sequence[Any],
    id_field: str,
) -> list[str]:
    """Collect unique non-blank option identifiers in catalog order."""
    ids: list[str] = []
    seen: set[str] = set()
    for item in entries:
        if isinstance(item, Mapping):
            raw_id = item.get(id_field)
            if isinstance(raw_id, str) and raw_id.strip():
                cleaned = raw_id.strip()
                if cleaned not in seen:
                    seen.add(cleaned)
                    ids.append(cleaned)
    return ids


def _resolve_binding_mode(binding: Mapping[str, Any]) -> str:
    """Resolve effective option_resolution_mode with legacy fallback for explicit lists."""
    raw_mode = binding.get("option_resolution_mode")
    if isinstance(raw_mode, str) and raw_mode.strip():
        return raw_mode.strip()
    if "selectable_option_ids" in binding:
        return "explicit_list"
    return "catalog_eligible"


def _is_entry_eligible_for_mode(
    item: Mapping[str, Any],
    *,
    mode: str,
    allowed_statuses: set[str],
) -> bool:
    """Return True when a catalog entry satisfies dynamic ADR resolution filters."""
    onboarding = str(item.get("onboarding_status", "")).strip().lower()
    if mode in {"catalog_active", "catalog_eligible"} and (
        onboarding in INELIGIBLE_ONBOARDING_STATUSES
    ):
        return False
    status = str(item.get("status", "active")).strip()
    if mode == "catalog_active":
        return status == "active"
    if allowed_statuses:
        return status in allowed_statuses
    return True


def _extract_excluded_ids(
    binding: Mapping[str, Any],
    actual_set: set[str],
    label: str,
) -> tuple[set[str], list[str]]:
    """Parse optional excluded_option_ids and flag any identifier absent from the catalog."""
    raw_excluded = binding.get("excluded_option_ids")
    if raw_excluded is None:
        return set(), []
    if not isinstance(raw_excluded, list):
        return set(), [f"{label}: excluded_option_ids must be an array"]
    excluded: set[str] = set()
    errors: list[str] = []
    for item in raw_excluded:
        if isinstance(item, str) and item.strip():
            cleaned = item.strip()
            excluded.add(cleaned)
            if cleaned not in actual_set:
                errors.append(f"{label}: excluded option {cleaned!r} absent from catalog")
    return excluded, errors


def _resolve_allowed_statuses(binding: Mapping[str, Any], mode: str) -> set[str]:
    """Resolve lifecycle status filter set for a dynamic ADR option resolution mode."""
    raw_statuses = binding.get("allowed_statuses")
    if isinstance(raw_statuses, list) and raw_statuses:
        return {str(status).strip() for status in raw_statuses if isinstance(status, str)}
    if mode == "catalog_eligible":
        return {"active", "planned"}
    if mode == "catalog_active":
        return {"active"}
    return set()


def _resolve_dynamic_option_ids(
    entries: Sequence[Any],
    *,
    id_field: str,
    mode: str,
    binding: Mapping[str, Any],
    excluded: set[str],
) -> list[str]:
    """Derive selectable option IDs dynamically from catalog entries for non-explicit modes."""
    allowed_statuses = _resolve_allowed_statuses(binding, mode)
    selected: list[str] = []
    seen: set[str] = set()
    for item in entries:
        if not isinstance(item, Mapping):
            continue
        raw_id = item.get(id_field)
        if not isinstance(raw_id, str) or not raw_id.strip():
            continue
        opt_id = raw_id.strip()
        if opt_id in excluded or opt_id in seen:
            continue
        if _is_entry_eligible_for_mode(item, mode=mode, allowed_statuses=allowed_statuses):
            seen.add(opt_id)
            selected.append(opt_id)
    return selected


def _resolve_explicit_option_ids(
    binding: Mapping[str, Any],
    actual_set: set[str],
    excluded: set[str],
    label: str,
) -> tuple[list[str], list[str]]:
    """Resolve and validate selectable_option_ids for explicit_list mode."""
    raw_selectable = binding.get("selectable_option_ids")
    selectable = (
        [str(item).strip() for item in raw_selectable if isinstance(item, str) and item.strip()]
        if isinstance(raw_selectable, list)
        else []
    )
    errors: list[str] = []
    if not selectable:
        errors.append(f"{label}: selectable_option_ids must be non-empty for explicit_list mode")
    for opt_id in selectable:
        if opt_id not in actual_set:
            errors.append(f"{label}: option {opt_id!r} absent from catalog")
    return [opt_id for opt_id in selectable if opt_id not in excluded], errors


def resolve_adr_selectable_options(
    binding: Mapping[str, Any],
    catalog_data: Mapping[str, Any],
    *,
    label: str = "adr",
) -> tuple[list[str], list[str]]:
    """Resolve effective selectable option IDs dynamically from a catalog-backed ADR binding."""
    collection_key = str(binding.get("collection_key", "")).strip()
    id_field = str(binding.get("option_id_field", "")).strip()
    entries = catalog_data.get(collection_key)
    if not isinstance(entries, list):
        return [], [f"{label}: missing array {collection_key!r} in catalog"]

    mode = _resolve_binding_mode(binding)
    if mode not in VALID_ADR_OPTION_RESOLUTION_MODES:
        return [], [f"{label}: unsupported option_resolution_mode {mode!r}"]

    actual_set = set(_extract_catalog_option_ids(entries, id_field))
    excluded, errors = _extract_excluded_ids(binding, actual_set, label)

    if mode == "explicit_list":
        selectable, explicit_errors = _resolve_explicit_option_ids(
            binding,
            actual_set,
            excluded,
            label,
        )
        errors.extend(explicit_errors)
    else:
        if "selectable_option_ids" in binding:
            errors.append(
                f"{label}: dynamic option_resolution_mode {mode!r} omits hardcoded "
                "selectable_option_ids"
            )
        selectable = _resolve_dynamic_option_ids(
            entries,
            id_field=id_field,
            mode=mode,
            binding=binding,
            excluded=excluded,
        )

    if not selectable and not errors:
        errors.append(f"{label}: resolved selectable option set is empty")
    return selectable, errors


def _validate_binding_option_ids(
    adr_id: str,
    topic_id: str,
    binding: Mapping[str, Any],
    catalog_data: Mapping[str, Any],
) -> list[str]:
    """Verify default_option_id and dynamically resolved option IDs align with ``catalog_data``."""
    label = f"adr {adr_id} ({topic_id})"
    selectable, errors = resolve_adr_selectable_options(binding, catalog_data, label=label)
    collection_key = str(binding.get("collection_key", "")).strip()
    id_field = str(binding.get("option_id_field", "")).strip()
    entries = catalog_data.get(collection_key)
    actual_ids = (
        set(_extract_catalog_option_ids(entries, id_field)) if isinstance(entries, list) else set()
    )

    default_id = str(binding.get("default_option_id", "")).strip()
    if not default_id or default_id not in actual_ids:
        errors.append(f"{label}: default_option_id {default_id!r} absent")
    elif selectable and default_id not in selectable:
        errors.append(f"{label}: default_option_id {default_id!r} outside selectable set")
    return errors


def _validate_adr_option_binding(
    adr_id: str,
    binding: Mapping[str, Any],
    adr_text: str,
    base_dir: Path,
) -> list[str]:
    """Validate one catalog-backed ADR option binding against its disk catalog and schema."""
    topic_id = str(binding.get("topic_id", "unknown")).strip() or "unknown"
    catalog_ref = str(binding.get("catalog_path", "")).strip()
    schema_ref = str(binding.get("schema_path", "")).strip()
    if not catalog_ref or not schema_ref:
        return [f"adr {adr_id} ({topic_id}): catalog_path and schema_path are required"]

    catalog_path = base_dir / catalog_ref
    schema_path = base_dir / schema_ref
    data, read_err = _read_catalog_json(catalog_path)
    if read_err is not None or data is None:
        return [f"adr {adr_id} ({topic_id}): {read_err}"]
    if not schema_path.is_file():
        return [f"adr {adr_id} ({topic_id}): schema file missing ({schema_ref})"]

    errors: list[str] = []
    try:
        schema = load_schema(schema_path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return [f"adr {adr_id} ({topic_id}): invalid schema ({schema_ref}): {exc}"]
    schema_errs = validate_payload(data, schema)
    if schema_errs:
        errors.append(f"adr {adr_id} ({topic_id}): schema validation failed ({schema_errs})")
    errors.extend(_validate_binding_option_ids(adr_id, topic_id, binding, data))
    if catalog_ref not in adr_text:
        errors.append(f"adr {adr_id} ({topic_id}): markdown doc omits reference to {catalog_ref}")
    return errors


def _validate_adr_disposition_rules(
    adr_id: str,
    entry: Mapping[str, Any],
    *,
    disk_status: str | None,
    file_ref: str,
) -> list[str]:
    """Validate status-to-disposition alignment and deferred ADR rationale/triggers."""
    errors: list[str] = []
    doc_status = str(entry.get("document_status", "")).strip().lower()
    if disk_status != doc_status:
        errors.append(
            f"adr {adr_id}: document_status {doc_status!r} differs from disk status {disk_status!r}"
        )
    disposition = str(entry.get("review_disposition", "")).strip().lower()
    if disposition == "accepted" and disk_status != "accepted":
        errors.append(
            f"adr {adr_id}: accepted review_disposition requires accepted status in {file_ref}"
        )
    if disposition == "deferred":
        rationale = entry.get("deferral_rationale")
        if not isinstance(rationale, str) or not rationale.strip():
            errors.append(f"adr {adr_id}: deferred ADR requires non-blank deferral_rationale")
        triggers = entry.get("revisit_triggers")
        if not isinstance(triggers, list) or not triggers:
            errors.append(f"adr {adr_id}: deferred ADR requires at least one revisit trigger")
    return errors


def _validate_adr_option_bindings(
    adr_id: str,
    entry: Mapping[str, Any],
    adr_text: str,
    base_dir: Path,
) -> list[str]:
    """Validate catalog-backed ADR ``option_catalogs`` bindings against disk catalogs."""
    disposition = str(entry.get("review_disposition", "")).strip().lower()
    raw_bindings = entry.get("option_catalogs")
    if disposition == "catalog_backed" and (not isinstance(raw_bindings, list) or not raw_bindings):
        return [f"adr {adr_id}: catalog_backed ADR requires non-empty option_catalogs"]
    if not isinstance(raw_bindings, list):
        return []
    errors: list[str] = []
    for binding in raw_bindings:
        if isinstance(binding, Mapping):
            errors.extend(_validate_adr_option_binding(adr_id, binding, adr_text, base_dir))
    return errors


def _validate_single_adr_catalog_entry(
    entry: Mapping[str, Any],
    base_dir: Path,
) -> list[str]:
    """Validate file existence, status alignment, and catalog-backed or deferred metadata."""
    adr_id = str(entry.get("adr_id", "unknown"))
    file_ref = str(entry.get("file_path", "")).strip()
    if not file_ref:
        return [f"adr {adr_id}: missing file_path"]
    adr_path = base_dir / file_ref
    if not adr_path.is_file():
        return [f"adr {adr_id}: file missing on disk ({file_ref})"]

    adr_text = adr_path.read_text(encoding="utf-8")
    disk_status = extract_adr_status(adr_path)
    errors = _validate_adr_disposition_rules(
        adr_id,
        entry,
        disk_status=disk_status,
        file_ref=file_ref,
    )
    errors.extend(_validate_adr_option_bindings(adr_id, entry, adr_text, base_dir))
    return errors


def _find_adr_topic_binding(
    entries: Sequence[Mapping[str, Any]],
    adr_id: str,
    topic_id: str,
) -> tuple[Mapping[str, Any] | None, str | None]:
    """Locate one ``option_catalogs`` binding by ``adr_id`` and ``topic_id``."""
    target_adr = next((e for e in entries if str(e.get("adr_id", "")).strip() == adr_id), None)
    if target_adr is None:
        return None, f"adr_id missing from catalog: {adr_id}"
    bindings = target_adr.get("option_catalogs", [])
    if not isinstance(bindings, list):
        return None, f"adr {adr_id}: missing option_catalogs"
    for item in bindings:
        if isinstance(item, Mapping) and str(item.get("topic_id", "")).strip() == topic_id:
            return item, None
    return None, f"adr {adr_id}: topic_id missing from option_catalogs: {topic_id}"


def _load_adr_binding_and_target(
    adr_id: str,
    topic_id: str,
    *,
    base_dir: Path,
    adrs_catalog_path: Path | None,
) -> tuple[Mapping[str, Any] | None, dict[str, Any] | None, str | None]:
    """Load an ADR topic binding alongside its backing JSON catalog payload."""
    catalog_path = adrs_catalog_path or (base_dir / ADRS_CATALOG_PATH)
    entries, load_errors = load_adrs_catalog(catalog_path)
    if load_errors:
        return None, None, "; ".join(load_errors)
    binding, bind_err = _find_adr_topic_binding(entries, adr_id.strip(), topic_id.strip())
    if bind_err is not None or binding is None:
        return None, None, bind_err
    target_data, read_err = _read_catalog_json(base_dir / str(binding["catalog_path"]))
    if read_err is not None or target_data is None:
        return None, None, read_err
    return binding, target_data, None


def list_adr_selectable_options(
    adr_id: str,
    topic_id: str,
    *,
    base_dir: Path = Path("."),
    adrs_catalog_path: Path | None = None,
) -> tuple[list[str], str | None]:
    """Return the dynamically resolved selectable option IDs for one ADR topic binding."""
    binding, target_data, err = _load_adr_binding_and_target(
        adr_id,
        topic_id,
        base_dir=base_dir,
        adrs_catalog_path=adrs_catalog_path,
    )
    if err is not None or binding is None or target_data is None:
        return [], err
    selectable, sel_errors = resolve_adr_selectable_options(
        binding,
        target_data,
        label=f"adr {adr_id} ({topic_id})",
    )
    return ([], "; ".join(sel_errors)) if sel_errors else (selectable, None)


def resolve_adr_option(
    adr_id: str,
    topic_id: str,
    *,
    requested_option_id: str | None = None,
    base_dir: Path = Path("."),
    adrs_catalog_path: Path | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Dynamically resolve one selectable architectural option from an ADR-backed catalog."""
    binding, target_data, err = _load_adr_binding_and_target(
        adr_id,
        topic_id,
        base_dir=base_dir,
        adrs_catalog_path=adrs_catalog_path,
    )
    if err is not None or binding is None or target_data is None:
        return None, err

    selectable, sel_errors = resolve_adr_selectable_options(
        binding,
        target_data,
        label=f"adr {adr_id} ({topic_id})",
    )
    if sel_errors:
        return None, "; ".join(sel_errors)

    option_id = (
        requested_option_id.strip()
        if isinstance(requested_option_id, str) and requested_option_id.strip()
        else str(binding.get("default_option_id", "")).strip()
    )
    if option_id not in selectable:
        return None, f"adr {adr_id} ({topic_id}): option {option_id!r} outside {selectable}"

    id_field = str(binding["option_id_field"])
    match = next(
        (
            dict(item)
            for item in target_data.get(str(binding["collection_key"]), [])
            if isinstance(item, Mapping) and str(item.get(id_field, "")).strip() == option_id
        ),
        None,
    )
    if match is not None:
        return match, None
    return None, f"adr {adr_id} ({topic_id}): option {option_id!r} absent from backing catalog"


def validate_adrs_catalog_sync(
    base_dir: Path = Path("."),
    *,
    adrs_catalog_path: Path | None = None,
) -> list[str]:
    """Verify ``docs/adr/*.md`` files and ``catalogs/adrs.json`` stay synchronized."""
    catalog_path = adrs_catalog_path or (base_dir / ADRS_CATALOG_PATH)
    entries, load_errors = load_adrs_catalog(catalog_path)
    if load_errors:
        return load_errors

    errors: list[str] = []
    cataloged_files: set[Path] = set()
    for entry in entries:
        file_ref = str(entry.get("file_path", "")).strip()
        if file_ref:
            cataloged_files.add((base_dir / file_ref).resolve())
        errors.extend(_validate_single_adr_catalog_entry(entry, base_dir))

    adr_dir = base_dir / "docs" / "adr"
    if adr_dir.is_dir():
        for adr_file in sorted(adr_dir.glob("*.md")):
            if adr_file.resolve() not in cataloged_files:
                rel = adr_file.relative_to(base_dir).as_posix()
                errors.append(f"untracked ADR file absent from catalogs/adrs.json: {rel}")
    return errors


def _extract_slice_status_map(
    path: Path,
    collection_key: str,
) -> dict[str, str]:
    """Map ``slice_id`` values to status strings from one roadmap catalog file."""
    data, err = _read_catalog_json(path)
    if err is not None or data is None:
        return {}
    raw_slices = data.get(collection_key, [])
    if not isinstance(raw_slices, list):
        return {}
    return {
        str(item["slice_id"]).strip(): str(item.get("status", "")).strip()
        for item in raw_slices
        if isinstance(item, Mapping) and isinstance(item.get("slice_id"), str)
    }


def _load_slice_statuses(
    roadmap_path: Path,
    completed_roadmap_path: Path | None = None,
) -> dict[str, str]:
    """Map roadmap ``slice_id`` values to status strings across active and completed stores."""
    statuses: dict[str, str] = {}
    if completed_roadmap_path is not None and completed_roadmap_path.is_file():
        statuses.update(_extract_slice_status_map(completed_roadmap_path, "completed_slices"))
    statuses.update(_extract_slice_status_map(roadmap_path, "slices"))
    return statuses


def _revisit_trigger_matched(
    trigger: Mapping[str, Any],
    *,
    slice_statuses: Mapping[str, str],
    metrics: Mapping[str, float],
    event_set: set[str],
) -> bool:
    """Return True when a single ADR revisit trigger condition is currently satisfied."""
    matched = bool(trigger.get("satisfied") is True)
    if not matched:
        trigger_type = str(trigger.get("trigger_type", "")).strip()
        target = str(trigger.get("target", "")).strip()
        if trigger_type == "slice_status":
            expected = str(trigger.get("expected_value") or "completed").strip()
            matched = slice_statuses.get(target) == expected
        elif trigger_type == "metric_threshold":
            threshold = trigger.get("threshold")
            observed = metrics.get(target)
            matched = (
                isinstance(threshold, int | float)
                and not isinstance(threshold, bool)
                and isinstance(observed, int | float)
                and not isinstance(observed, bool)
                and float(observed) >= float(threshold)
            )
        elif trigger_type == "event":
            matched = target in event_set
    return matched


def _matched_triggers_for_adr(
    entry: Mapping[str, Any],
    *,
    slice_statuses: Mapping[str, str],
    metrics: Mapping[str, float],
    event_set: set[str],
) -> list[str]:
    """Return matched revisit trigger IDs for a single ADR catalog entry."""
    triggers = entry.get("revisit_triggers", [])
    if not isinstance(triggers, list):
        return []
    return [
        str(trigger["trigger_id"])
        for trigger in triggers
        if isinstance(trigger, Mapping)
        and _revisit_trigger_matched(
            trigger,
            slice_statuses=slice_statuses,
            metrics=metrics,
            event_set=event_set,
        )
    ]


def evaluate_adr_revisit_triggers(  # noqa: PLR0913
    base_dir: Path = Path("."),
    *,
    adrs_catalog_path: Path | None = None,
    roadmap_catalog_path: Path | None = None,
    completed_roadmap_path: Path | None = None,
    metrics: Mapping[str, float] | None = None,
    events: Collection[str] = (),
) -> list[dict[str, Any]]:
    """Evaluate deferred/proposed ADR revisit triggers against roadmaps, metrics, and events."""
    catalog_path = adrs_catalog_path or (base_dir / ADRS_CATALOG_PATH)
    roadmap_path = roadmap_catalog_path or (base_dir / ROADMAP_CATALOG_PATH)
    resolved_completed = (
        completed_roadmap_path
        if completed_roadmap_path is not None
        else (
            roadmap_catalog_path.parent / "roadmap_completed.json"
            if roadmap_catalog_path is not None
            else (base_dir / ROADMAP_COMPLETED_CATALOG_PATH)
        )
    )
    entries, load_errors = load_adrs_catalog(catalog_path)
    if load_errors:
        return []

    slice_statuses = _load_slice_statuses(roadmap_path, resolved_completed)
    metric_map: Mapping[str, float] = metrics if isinstance(metrics, Mapping) else {}
    event_set = {str(item).strip() for item in events if isinstance(item, str) and item.strip()}

    due: list[dict[str, Any]] = []
    for entry in entries:
        disposition = str(entry.get("review_disposition", "")).strip().lower()
        if disposition not in {"catalog_backed", "deferred", "pending_review"}:
            continue
        matched = _matched_triggers_for_adr(
            entry,
            slice_statuses=slice_statuses,
            metrics=metric_map,
            event_set=event_set,
        )
        if matched:
            due.append(
                {
                    "adr_id": str(entry["adr_id"]),
                    "file_path": str(entry.get("file_path", "")),
                    "review_disposition": disposition,
                    "revisit_owner_role": str(entry.get("revisit_owner_role", "developer")),
                    "matched_triggers": matched,
                }
            )
    return due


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
