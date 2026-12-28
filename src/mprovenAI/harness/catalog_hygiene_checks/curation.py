"""Retention protection, curation actions, and catalog hygiene audits."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks import GATES_CATALOG_PATH, META_CATALOG_PATH
from mprovenAI.harness.catalog_hygiene_checks.candidate_checks import (
    _check_candidate_onboarding_preset_entry,
)
from mprovenAI.harness.catalog_hygiene_checks.line_ratchet import catalog_line_cap_check
from mprovenAI.harness.catalog_hygiene_checks.loaders import (
    _load_gates_schema_map,
    _read_json_dict,
    _validate_strict_schema_file,
    discover_catalog_paths,
    iter_catalog_source_files,
    load_catalog_registry,
)

__all__ = [
    "audit_catalog_hygiene",
    "catalog_line_cap_check",
    "validate_catalog_curation_action",
]


def _evaluate_registered_curation_action(
    catalog_file: str,
    action: str,
    reg_entry: Mapping[str, Any],
    protected_classes: set[str],
) -> dict[str, Any]:
    """Evaluate retirement or split curation rules for a registered catalog entry."""
    retention_class = str(reg_entry.get("retention_class", "")).strip()
    is_protected = (
        retention_class in protected_classes or reg_entry.get("allow_retirement") is not True
    )
    if action in {"retire", "remove"}:
        if is_protected:
            return {
                "status": "blocked",
                "retention_protected": True,
                "errors": [
                    f"curation_action ({catalog_file}): retention_class {retention_class!r} "
                    "protects long-term catalogs from retirement or removal"
                ],
            }
        return {"status": "allowed", "retention_protected": False, "errors": []}

    if action in {"split", "archive_completed"}:
        policy = reg_entry.get("curation_policy", {})
        strategy = str(policy.get("split_strategy", "keep_unified")).strip()
        note = policy.get("split_plan_note")
        if strategy == "keep_unified" or not isinstance(note, str) or not note.strip():
            return {
                "status": "blocked",
                "retention_protected": is_protected,
                "errors": [
                    f"curation_action ({catalog_file}): {action} requires split_strategy "
                    "and split_plan_note in catalogs/meta.json"
                ],
            }
        return {"status": "allowed", "retention_protected": is_protected, "errors": []}

    return {
        "status": "blocked",
        "retention_protected": is_protected,
        "errors": [f"curation_action ({catalog_file}): unsupported action {action!r}"],
    }


def validate_catalog_curation_action(
    action_payload: Mapping[str, Any],
    *,
    base_dir: Path = Path("."),
    meta_path: Path | None = None,
) -> dict[str, Any]:
    """Enforce long-term retention protection and split-plan requirements on curation actions."""
    resolved_meta = meta_path or (base_dir / META_CATALOG_PATH)
    registry, protected_classes, reg_errors = load_catalog_registry(resolved_meta)
    if reg_errors:
        return {"status": "blocked", "retention_protected": True, "errors": reg_errors}

    catalog_file = str(action_payload.get("catalog_file", "")).strip()
    action = str(action_payload.get("action", "")).strip()
    reg_entry = registry.get(catalog_file)
    if reg_entry is None:
        return {
            "status": "blocked",
            "retention_protected": True,
            "errors": [f"curation_action: unregistered catalog {catalog_file!r}"],
        }
    return _evaluate_registered_curation_action(catalog_file, action, reg_entry, protected_classes)


def _check_unique_catalog_ids(
    catalog_file: str,
    entries: Sequence[Any],
    id_field: str,
) -> list[str]:
    """Return duplicate entry ID diagnostics for one catalog array."""
    seen: set[str] = set()
    errors: list[str] = []
    for item in entries:
        if not isinstance(item, Mapping):
            continue
        raw_id = item.get(id_field)
        if not isinstance(raw_id, str) or not raw_id.strip():
            continue
        cleaned = raw_id.strip()
        if cleaned in seen:
            errors.append(f"{catalog_file}: duplicate {id_field} {cleaned!r}")
        else:
            seen.add(cleaned)
    return errors


def _evaluate_curation_size_bounds(
    catalog_file: str,
    *,
    lines: int,
    entry_count: int,
    curation: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, list[str]]:
    """Evaluate catalog size thresholds and confirm oversized catalogs declare split metadata."""
    max_lines = int(curation.get("max_recommended_lines", 600))
    max_entries = int(curation.get("max_recommended_entries", 30))
    if lines <= max_lines and entry_count <= max_entries:
        return None, []
    strategy = str(curation.get("split_strategy", "keep_unified")).strip()
    note = curation.get("split_plan_note")
    info = {
        "catalog_file": catalog_file,
        "lines": lines,
        "max_recommended_lines": max_lines,
        "entries": entry_count,
        "max_recommended_entries": max_entries,
        "split_strategy": strategy,
        "split_plan_note": note,
    }
    if strategy == "keep_unified" or not isinstance(note, str) or not note.strip():
        return info, [
            f"{catalog_file}: exceeds curation bounds (lines={lines}/{max_lines}, "
            f"entries={entry_count}/{max_entries}) without split_strategy and split_plan_note"
        ]
    return info, []


def _audit_catalog_entries_hygiene(
    catalog_file: str,
    entries: Any,
    id_field: Any,
    base_dir: Path,
) -> list[str]:
    """Run unique-ID and preset cross-reference audits over loaded catalog entries."""
    if not isinstance(entries, list):
        return []
    errors: list[str] = []
    if isinstance(id_field, str):
        errors.extend(_check_unique_catalog_ids(catalog_file, entries, id_field))
    if catalog_file == "onboarding_presets.json":
        for preset in entries:
            if isinstance(preset, Mapping):
                errors.extend(_check_candidate_onboarding_preset_entry(preset, base_dir=base_dir))
    return errors


def _max_shard_entry_count(source_files: Sequence[Path], collection_key: str) -> int:
    """Return the maximum single-shard collection entry count across shard files."""
    max_count = 0
    for src in source_files:
        shard_data, err = _read_json_dict(src)
        if err is None and shard_data is not None:
            raw = shard_data.get(collection_key)
            if isinstance(raw, list):
                max_count = max(max_count, len(raw))
    return max_count


def _measure_catalog_size(
    cat_path: Path,
    data: Mapping[str, Any],
    collection_key: Any,
) -> tuple[int, list[Any], int, int]:
    """Return ``(max_lines, entries, total_entries, bounded_entries)`` for one catalog."""
    source_files = iter_catalog_source_files(cat_path)
    lines = max(
        (len(src.read_text(encoding="utf-8").splitlines()) for src in source_files),
        default=0,
    )
    raw_entries = data.get(collection_key, []) if isinstance(collection_key, str) else []
    entries = raw_entries if isinstance(raw_entries, list) else []
    total_entries = len(entries)
    is_sharded = len(source_files) > 1 or (bool(source_files) and source_files[0] != cat_path)
    bounded_entries = (
        _max_shard_entry_count(source_files, collection_key)
        if is_sharded and isinstance(collection_key, str)
        else total_entries
    )
    return lines, entries, total_entries, bounded_entries


def _audit_single_registered_catalog(  # noqa: PLR0913
    catalog_file: str,
    reg_entry: Mapping[str, Any],
    *,
    registry: Mapping[str, Mapping[str, Any]],
    protected_classes: set[str],
    schema_map: Mapping[str, str],
    base_dir: Path,
) -> tuple[list[str], dict[str, Any] | None, dict[str, Any]]:
    """Audit schema parity, retention rules, unique IDs, and curation bounds for one catalog."""
    errors: list[str] = []
    retention_class = str(reg_entry.get("retention_class", "")).strip()
    if retention_class in protected_classes and reg_entry.get("allow_retirement") is not False:
        errors.append(
            f"{catalog_file}: protected retention_class {retention_class!r} requires "
            "allow_retirement=false"
        )

    expected_schema = str(reg_entry.get("schema_path", "")).strip()
    if schema_map and schema_map.get(catalog_file) != expected_schema:
        errors.append(
            f"{catalog_file}: meta.json schema_path {expected_schema!r} differs from "
            f"gates.json schema_map {schema_map.get(catalog_file)!r}"
        )
    errors.extend(_validate_strict_schema_file(base_dir / expected_schema, catalog_file))

    curation = reg_entry.get("curation_policy", {})
    for target in curation.get("overlap_watch_targets", []):
        if str(target).strip() not in registry:
            errors.append(f"{catalog_file}: overlap_watch_target {target!r} unregistered")

    cat_path = base_dir / "catalogs" / catalog_file
    data, read_err = _read_json_dict(cat_path)
    if read_err is not None or data is None:
        return [*errors, read_err or f"missing {cat_path}"], None, {"catalog_file": catalog_file}

    lines, entries, total_entry_count, bounded_entry_count = _measure_catalog_size(
        cat_path, data, reg_entry.get("collection_key")
    )
    errors.extend(
        _audit_catalog_entries_hygiene(
            catalog_file,
            entries,
            reg_entry.get("entry_id_field"),
            base_dir,
        )
    )

    oversized_info, size_errors = _evaluate_curation_size_bounds(
        catalog_file,
        lines=lines,
        entry_count=bounded_entry_count,
        curation=curation,
    )
    errors.extend(size_errors)
    metrics = {
        "catalog_file": catalog_file,
        "retention_class": retention_class,
        "lines": lines,
        "entries": total_entry_count,
    }
    return errors, oversized_info, metrics


def audit_catalog_hygiene(
    base_dir: Path = Path("."),
    *,
    meta_path: Path | None = None,
    gates_path: Path | None = None,
) -> dict[str, Any]:
    """Audit catalog registry, retention protection, unique IDs, and curation bounds."""
    resolved_meta = meta_path or (base_dir / META_CATALOG_PATH)
    resolved_gates = gates_path or (base_dir / GATES_CATALOG_PATH)
    registry, protected_classes, errors = load_catalog_registry(resolved_meta)
    schema_map = _load_gates_schema_map(resolved_gates)

    catalogs_dir = base_dir / "catalogs"
    disk_catalogs = discover_catalog_paths(catalogs_dir)
    for filename, _target in disk_catalogs:
        if filename not in registry:
            errors.append(f"unregistered catalog file absent from catalogs/meta.json: {filename}")

    oversized: list[dict[str, Any]] = []
    protected_catalogs: list[str] = []
    metrics: list[dict[str, Any]] = []
    for catalog_file in sorted(registry):
        reg_entry = registry[catalog_file]
        if str(reg_entry.get("retention_class", "")).strip() in protected_classes:
            protected_catalogs.append(catalog_file)
        cat_errors, oversized_info, cat_metrics = _audit_single_registered_catalog(
            catalog_file,
            reg_entry,
            registry=registry,
            protected_classes=protected_classes,
            schema_map=schema_map,
            base_dir=base_dir,
        )
        errors.extend(cat_errors)
        if oversized_info is not None:
            oversized.append(oversized_info)
        metrics.append(cat_metrics)

    return {
        "errors": errors,
        "oversized_catalogs": oversized,
        "protected_catalogs": protected_catalogs,
        "catalog_metrics": metrics,
    }
