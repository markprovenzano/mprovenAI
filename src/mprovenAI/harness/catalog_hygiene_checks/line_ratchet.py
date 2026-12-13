"""Per-file and per-shard catalog line-cap ratchet checks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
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


def _catalog_line_issue(
    catalog_file: str,
    lines: int,
    max_lines: int,
    recorded_cap: int | None,
) -> str | None:
    """Return a catalog line-ratchet finding, or None when the file is within cap."""
    if recorded_cap is None:
        if lines > max_lines:
            return f"{catalog_file}: {lines} lines exceeds max_recommended_lines {max_lines}"
        return None
    if lines <= max_lines:
        return (
            f"{catalog_file}: {lines} lines is within max_recommended_lines {max_lines}; "
            "remove this catalog from grandfathered_catalog_line_caps so the ratchet only tightens"
        )
    if lines > recorded_cap:
        return f"{catalog_file}: {lines} lines exceeds grandfathered catalog cap {recorded_cap}"
    return None


def _coerce_catalog_caps(raw: Mapping[str, int] | None) -> dict[str, int]:
    """Keep positive integer caps keyed by catalog file name."""
    if not isinstance(raw, Mapping):
        return {}
    return {
        key: value for key, value in raw.items() if isinstance(key, str) and _positive_int(value)
    }


def _absent_catalog_cap(catalog_file: str) -> str:
    """Return the tightening message for a grandfathered catalog that is absent."""
    return (
        f"{catalog_file}: grandfathered catalog is absent; "
        "remove it from grandfathered_catalog_line_caps so the ratchet only tightens"
    )


def _source_line_count(path: Path) -> int:
    """Return the UTF-8 line count for one catalog source file."""
    return len(path.read_text(encoding="utf-8").splitlines())


def _shard_line_findings(
    shard_counts: Sequence[tuple[Path, int]],
    catalogs_dir: Path,
    max_lines: int,
    recorded: int | None,
) -> list[str]:
    """Return per-shard line-cap violations for a folder-backed catalog."""
    findings: list[str] = []
    for src, lines in shard_counts:
        rel = src.relative_to(catalogs_dir).as_posix()
        if recorded is None and lines > max_lines:
            findings.append(f"{rel}: {lines} lines exceeds max_recommended_lines {max_lines}")
        elif recorded is not None and lines > recorded:
            findings.append(f"{rel}: {lines} lines exceeds grandfathered catalog cap {recorded}")
    return findings


def _check_catalog_source_line_caps(
    catalog_file: str,
    catalogs_dir: Path,
    max_lines: int,
    recorded: int | None,
) -> list[str]:
    """Evaluate line-cap findings across a single catalog file or each shard file in a folder."""
    cat_path = catalogs_dir / catalog_file
    source_files = iter_catalog_source_files(cat_path)
    if not source_files:
        return [_absent_catalog_cap(catalog_file)] if recorded is not None else []
    if len(source_files) == 1 and source_files[0] == cat_path:
        issue = _catalog_line_issue(catalog_file, _source_line_count(cat_path), max_lines, recorded)
        return [issue] if issue is not None else []
    shard_counts = [(src, _source_line_count(src)) for src in source_files]
    max_shard = max(count for _, count in shard_counts)
    if recorded is not None and max_shard <= max_lines:
        issue = _catalog_line_issue(catalog_file, max_shard, max_lines, recorded)
        return [issue] if issue is not None else []
    return _shard_line_findings(shard_counts, catalogs_dir, max_lines, recorded)


def catalog_line_cap_check(
    base_dir: Path = Path("."),
    grandfathered_caps: Mapping[str, int] | None = None,
    *,
    meta_path: Path | None = None,
) -> list[str]:
    """Return line-ratchet findings for catalogs above their recommended line count.

    Sharded catalogs are evaluated per shard file via ``iter_catalog_source_files``.
    Recorded catalogs that are absent or within ``max_recommended_lines`` surface a
    finding so the ratchet only tightens.
    """
    caps = _coerce_catalog_caps(grandfathered_caps)
    registry, _protected, reg_errors = load_catalog_registry(
        meta_path or (base_dir / META_CATALOG_PATH)
    )
    if reg_errors:
        return [f"catalog line ratchet: {item}" for item in reg_errors]
    catalogs_dir = base_dir / "catalogs"
    findings: list[str] = []
    seen = set(registry)
    for catalog_file in sorted(registry):
        findings.extend(
            _check_catalog_source_line_caps(
                catalog_file,
                catalogs_dir,
                _catalog_max_lines(registry[catalog_file]),
                caps.get(catalog_file),
            )
        )
    for catalog_file in sorted(caps):
        if catalog_file not in seen:
            findings.append(_absent_catalog_cap(catalog_file))
    return findings
