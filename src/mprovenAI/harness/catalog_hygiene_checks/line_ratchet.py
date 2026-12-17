"""Per-file and per-shard catalog line-cap checks."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks import META_CATALOG_PATH
from mprovenAI.harness.catalog_hygiene_checks.loaders import (
    iter_catalog_source_files,
    load_catalog_registry,
)


def _positive_int(value: Any) -> bool:
    """Return True when ``value`` is a positive integer line count."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _catalog_max_lines(reg_entry: Mapping[str, Any]) -> int:
    """Read max_recommended_lines from a registry entry, defaulting to 600."""
    curation = reg_entry.get("curation_policy", {})
    if isinstance(curation, Mapping) and _positive_int(curation.get("max_recommended_lines")):
        return int(curation["max_recommended_lines"])
    return 600


def _source_line_count(path: Path) -> int:
    """Return the UTF-8 line count for one catalog source file."""
    return len(path.read_text(encoding="utf-8").splitlines())


def _line_overage(rel: str, lines: int, max_lines: int) -> str | None:
    """Return a finding when ``lines`` exceeds the unconditional recommended cap."""
    if lines > max_lines:
        return f"{rel}: {lines} lines exceeds max_recommended_lines {max_lines}"
    return None


def _check_catalog_source_line_caps(
    catalog_file: str,
    catalogs_dir: Path,
    max_lines: int,
) -> list[str]:
    """Evaluate line-cap findings across a single catalog file or each shard file."""
    cat_path = catalogs_dir / catalog_file
    source_files = iter_catalog_source_files(cat_path)
    findings: list[str] = []
    for src in source_files:
        rel = catalog_file if src == cat_path else src.relative_to(catalogs_dir).as_posix()
        issue = _line_overage(rel, _source_line_count(src), max_lines)
        if issue is not None:
            findings.append(issue)
    return findings


def catalog_line_cap_check(
    base_dir: Path = Path("."),
    *,
    meta_path: Path | None = None,
) -> list[str]:
    """Return line-cap findings for catalogs above their recommended line count.

    Sharded catalogs are evaluated per shard file via ``iter_catalog_source_files``.
    Every source file sits at or under ``max_recommended_lines`` with zero recorded exceptions.
    """
    registry, _protected, reg_errors = load_catalog_registry(
        meta_path or (base_dir / META_CATALOG_PATH)
    )
    if reg_errors:
        return [f"catalog line ratchet: {item}" for item in reg_errors]
    catalogs_dir = base_dir / "catalogs"
    findings: list[str] = []
    for catalog_file in sorted(registry):
        findings.extend(
            _check_catalog_source_line_caps(
                catalog_file,
                catalogs_dir,
                _catalog_max_lines(registry[catalog_file]),
            )
        )
    return findings
