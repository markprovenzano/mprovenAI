"""Deterministic small-model context guardrail for package sprawl and doc paragraph budgets."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks.shard_loader import load_catalog_payload

DEFAULT_PACKAGE_ROOTS: tuple[str, ...] = ("src", "adapters")
DEFAULT_MAX_MODULES_PER_PACKAGE = 25
DEFAULT_DOC_BUDGET_TARGETS: tuple[str, ...] = ("docs/architecture.md", "HANDOFF.md")
DEFAULT_MAX_DOC_PARAGRAPH_CHARS = 1800
_MIN_NUMBERED_ITEM_LEN = 2
_SKIP_DIR_NAMES: frozenset[str] = frozenset({"__pycache__", ".git", ".venv", ".mypy_cache"})


def _pos_int(value: Any, fallback: int) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return int(value)
    return fallback


def _load_gate_policy(base_dir: Path) -> Mapping[str, Any]:
    doc, err = load_catalog_payload(base_dir / "catalogs" / "gates.json")
    if err is not None or not isinstance(doc, Mapping):
        return {}
    for gate in doc.get("gates") or ():
        if (
            isinstance(gate, Mapping)
            and gate.get("check_id") == "package_sprawl_and_doc_budget_gate"
            and isinstance(gate.get("sprawl_and_doc_budget_policy"), Mapping)
        ):
            return gate["sprawl_and_doc_budget_policy"]
    return {}


def count_package_modules(
    base_dir: Path,
    package_roots: Sequence[str] = DEFAULT_PACKAGE_ROOTS,
) -> dict[str, int]:
    """Return sorted ``{relative_package_dir: non_init_py_module_count}`` across roots."""
    counts: dict[str, int] = {}
    root = base_dir.resolve()
    for rel_root in package_roots:
        scan_root = root / rel_root
        if not scan_root.is_dir():
            continue
        for py_file in sorted(scan_root.rglob("*.py")):
            if py_file.name == "__init__.py" or not py_file.is_file():
                continue
            rel_parts = py_file.relative_to(root).parts
            if any(part in _SKIP_DIR_NAMES or part.startswith(".") for part in rel_parts[:-1]):
                continue
            pkg_rel = py_file.parent.relative_to(root).as_posix()
            counts[pkg_rel] = counts.get(pkg_rel, 0) + 1
    return dict(sorted(counts.items()))


def _check_package_sprawl(
    base_dir: Path,
    *,
    package_roots: Sequence[str],
    max_modules: int,
    grandfathered_caps: Mapping[str, int],
) -> list[str]:
    findings: list[str] = []
    if max_modules > DEFAULT_MAX_MODULES_PER_PACKAGE:
        findings.append(
            f"sprawl_and_doc_budget_policy: max_modules_per_package ({max_modules}) exceeds "
            f"locked ceiling {DEFAULT_MAX_MODULES_PER_PACKAGE}"
        )
    for pkg_rel, count in count_package_modules(base_dir, package_roots).items():
        allowed = grandfathered_caps.get(pkg_rel, max_modules)
        if count > allowed:
            label = "grandfathered ratchet ceiling" if pkg_rel in grandfathered_caps else "cap"
            findings.append(
                f"{pkg_rel}: {count} modules exceeds {label} {allowed}; "
                "split new helpers into a focused subpackage"
            )
    return findings


def _is_block_boundary(stripped: str) -> bool:
    """Return True for blank lines, headings, list items, blockquotes, or table rows."""
    return (
        not stripped
        or stripped.startswith(("#", "- ", "* ", "+ ", ">", "|", "---", "***"))
        or (
            len(stripped) > _MIN_NUMBERED_ITEM_LEN
            and stripped[0].isdigit()
            and ". " in stripped[:5]
        )
    )


def _flush_paragraph(
    rel: str, start_line: int, parts: list[str], max_chars: int, findings: list[str]
) -> None:
    if not parts:
        return
    combined = " ".join(parts)
    if len(combined) > max_chars:
        findings.append(
            f"{rel}:{start_line}: paragraph length {len(combined)} chars exceeds "
            f"max_doc_paragraph_chars {max_chars}; split into concise bullets or a reference doc"
        )
    parts.clear()


def _check_doc_file_budget(path: Path, rel: str, max_chars: int) -> list[str]:
    if not path.is_file():
        return [f"{rel}: required doc budget target missing on disk"]
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return [f"{rel}: unable to read ({exc})"]
    findings: list[str] = []
    in_fence = False
    para_parts: list[str] = []
    para_start = 1
    for lineno, raw_line in enumerate(lines, 1):
        stripped = raw_line.strip()
        if stripped.startswith(("```", "~~~")):
            _flush_paragraph(rel, para_start, para_parts, max_chars, findings)
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if len(raw_line) > max_chars:
            findings.append(
                f"{rel}:{lineno}: line length {len(raw_line)} chars exceeds "
                f"max_doc_paragraph_chars {max_chars}; split into concise bullets"
            )
            para_parts.clear()
            continue
        if _is_block_boundary(stripped):
            _flush_paragraph(rel, para_start, para_parts, max_chars, findings)
            if stripped and not stripped.startswith(("#", "|", "---", "***")):
                para_start = lineno
                para_parts.append(stripped)
            continue
        if not para_parts:
            para_start = lineno
        para_parts.append(stripped)
    _flush_paragraph(rel, para_start, para_parts, max_chars, findings)
    return findings


def _str_tuple(raw: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        return default
    cleaned = tuple(str(item).strip() for item in raw if str(item).strip())
    return cleaned or default


def _parse_grandfathered_caps(raw: Any) -> dict[str, int]:
    if not isinstance(raw, Mapping):
        return {}
    return {
        clean: int(cap)
        for pkg, cap in raw.items()
        if (clean := str(pkg).strip().replace("\\", "/"))
        and isinstance(cap, int)
        and not isinstance(cap, bool)
        and cap > 0
    }


def package_sprawl_and_doc_budget_check(
    base_dir: Path = Path("."),
    *,
    policy: Mapping[str, Any] | None = None,
) -> list[str]:
    """Enforce package module-count ratchets and small-model doc paragraph character budgets."""
    root = Path(base_dir)
    active = policy if isinstance(policy, Mapping) else _load_gate_policy(root)
    package_roots = _str_tuple(active.get("package_roots"), DEFAULT_PACKAGE_ROOTS)
    max_modules = _pos_int(active.get("max_modules_per_package"), DEFAULT_MAX_MODULES_PER_PACKAGE)
    grandfathered = _parse_grandfathered_caps(active.get("grandfathered_package_module_caps"))
    doc_targets = _str_tuple(active.get("doc_budget_targets"), DEFAULT_DOC_BUDGET_TARGETS)
    max_chars = _pos_int(active.get("max_doc_paragraph_chars"), DEFAULT_MAX_DOC_PARAGRAPH_CHARS)

    findings = _check_package_sprawl(
        root,
        package_roots=package_roots,
        max_modules=max_modules,
        grandfathered_caps=grandfathered,
    )
    for rel_doc in doc_targets:
        findings.extend(_check_doc_file_budget(root / rel_doc, rel_doc, max_chars))
    return findings


__all__ = [
    "DEFAULT_DOC_BUDGET_TARGETS",
    "DEFAULT_MAX_DOC_PARAGRAPH_CHARS",
    "DEFAULT_MAX_MODULES_PER_PACKAGE",
    "DEFAULT_PACKAGE_ROOTS",
    "count_package_modules",
    "package_sprawl_and_doc_budget_check",
]
