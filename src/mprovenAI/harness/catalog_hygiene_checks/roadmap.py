"""Roadmap archiving, provenance, and prioritization checks."""

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks import (
    DEFAULT_ROADMAP_ARCHIVE_POLICY,
    ROADMAP_CATALOG_PATH,
    ROADMAP_COMPLETED_CATALOG_PATH,
)
from mprovenAI.harness.catalog_hygiene_checks.loaders import (
    _check_text_hygiene,
    _read_json_dict,
    _validate_strict_schema_file,
)
from mprovenAI.harness.policy.roadmap_validation import validate_roadmap_slice_contracts
from mprovenAI.harness.runtime_policy import validate_roadmap_prioritization_policy
from mprovenAI.harness.validate import load_schema, validate_payload

_PR_REF_PATTERN = re.compile(r"^#\d+$")


_MERGED_COMMIT_PATTERN = re.compile(r"^[0-9a-fA-F]{7,64}$")


def _check_candidate_roadmap_entry(
    target_catalog: str,
    entry_payload: Mapping[str, Any],
    *,
    target_status: str,
    base_dir: Path,
) -> list[str]:
    """Enforce active-vs-completed roadmap placement and cross-store slice ID uniqueness."""
    errors: list[str] = []
    slice_id = str(entry_payload.get("slice_id", "")).strip()
    if target_catalog == "roadmap.json":
        if target_status == "completed" or entry_payload.get("status") == "completed":
            errors.append(
                f"roadmap.json ({slice_id}): completed slices belong in "
                "catalogs/roadmap_completed.json"
            )
        companion_path = base_dir / ROADMAP_COMPLETED_CATALOG_PATH
        companion_key = "completed_slices"
    else:
        if target_status != "completed" or entry_payload.get("status") != "completed":
            errors.append(
                f"roadmap_completed.json ({slice_id}): archive entries require status='completed'"
            )
        errors.extend(
            _completed_provenance_errors(
                entry_payload,
                entry_id=slice_id or "<missing_slice_id>",
                label="roadmap_completed.json",
            )
        )
        companion_path = base_dir / ROADMAP_CATALOG_PATH
        companion_key = "slices"

    companion_data, read_err = _read_json_dict(companion_path)
    if read_err is not None or companion_data is None:
        return [*errors, read_err or f"companion roadmap missing: {companion_path}"]
    companion_ids = {
        str(item.get("slice_id", "")).strip()
        for item in companion_data.get(companion_key, [])
        if isinstance(item, Mapping)
    }
    if slice_id and slice_id in companion_ids:
        errors.append(
            f"{target_catalog} ({slice_id}): duplicate slice_id already present in "
            f"{companion_path.name}"
        )
    return errors


def _resolve_archive_policy(  # noqa: PLR0913
    base_dir: Path,
    *,
    archive_policy: Mapping[str, Any] | None,
    roadmap_path: Path | None,
    completed_roadmap_path: Path | None,
    roadmap_schema_path: Path | None,
    completed_schema_path: Path | None,
) -> dict[str, Any]:
    """Merge caller overrides onto the declarative roadmap archive policy."""
    merged = {**DEFAULT_ROADMAP_ARCHIVE_POLICY, **(dict(archive_policy) if archive_policy else {})}
    return {
        "active_path": roadmap_path or (base_dir / str(merged["active_catalog_path"])),
        "completed_path": completed_roadmap_path
        or (base_dir / str(merged["completed_catalog_path"])),
        "active_schema": roadmap_schema_path or (base_dir / str(merged["active_schema_path"])),
        "completed_schema": completed_schema_path
        or (base_dir / str(merged["completed_schema_path"])),
        "active_key": str(merged["active_collection_key"]).strip(),
        "completed_key": str(merged["completed_collection_key"]).strip(),
        "id_field": str(merged["entry_id_field"]).strip(),
        "completed_status": str(merged["completed_status_value"]).strip(),
    }


def _load_and_validate_archive_store(
    catalog_path: Path,
    schema_path: Path,
    collection_key: str,
    label: str,
) -> tuple[list[Mapping[str, Any]], list[str]]:
    """Load one roadmap store, enforce strict Draft 2020-12 schema, and run text hygiene."""
    data, read_err = _read_json_dict(catalog_path)
    if read_err is not None or data is None:
        return [], [read_err or f"{label}: missing catalog {catalog_path}"]

    errors = _validate_strict_schema_file(schema_path, label)
    if not errors:
        schema_errs = validate_payload(data, load_schema(schema_path))
        if schema_errs:
            errors.append(f"{label}: schema errors={schema_errs}")
    errors.extend(_check_text_hygiene(label, data))

    raw_entries = data.get(collection_key)
    if not isinstance(raw_entries, list):
        errors.append(f"{label}: missing or invalid {collection_key!r} array")
        return [], errors
    entries = [item for item in raw_entries if isinstance(item, Mapping)]
    return entries, errors


def _index_and_check_archive_entries(
    entries: Sequence[Mapping[str, Any]],
    *,
    id_field: str,
    completed_status: str,
    expect_completed: bool,
    label: str,
) -> tuple[dict[str, Mapping[str, Any]], list[str]]:
    """Index entries by ID and enforce active-vs-completed status and PR provenance."""
    by_id: dict[str, Mapping[str, Any]] = {}
    errors: list[str] = []
    for index, entry in enumerate(entries):
        entry_id = str(entry.get(id_field, "")).strip()
        if not entry_id:
            errors.append(f"{label}[{index}]: missing {id_field}")
            continue
        if entry_id in by_id:
            errors.append(f"{label}: duplicate {id_field} {entry_id!r}")
            continue
        by_id[entry_id] = entry
        status = str(entry.get("status", "")).strip()
        if expect_completed:
            if status != completed_status:
                errors.append(
                    f"{label} ({entry_id}): archived entry status {status!r} must equal "
                    f"{completed_status!r}"
                )
            errors.extend(_completed_provenance_errors(entry, entry_id=entry_id, label=label))
        elif status == completed_status:
            errors.append(
                f"{label} ({entry_id}): completed slice belongs in completed-roadmap archive"
            )
    return by_id, errors


def _check_cross_store_dependencies(
    active_by_id: Mapping[str, Mapping[str, Any]],
    completed_by_id: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Verify every slice dependency resolves cleanly across active and completed stores."""
    errors: list[str] = []
    all_ids = set(active_by_id) | set(completed_by_id)
    for store_label, entries_map in (
        ("roadmap.json", active_by_id),
        ("roadmap_completed.json", completed_by_id),
    ):
        for entry_id, entry in entries_map.items():
            raw_deps = entry.get("dependencies", [])
            if not isinstance(raw_deps, list):
                continue
            for dep in raw_deps:
                dep_id = str(dep).strip()
                if dep_id == entry_id:
                    errors.append(f"{store_label} ({entry_id}): self-dependency is invalid")
                elif dep_id not in all_ids:
                    errors.append(
                        f"{store_label} ({entry_id}): dependency {dep_id!r} absent from "
                        "active and completed roadmaps"
                    )
    return errors


def _completed_provenance_errors(
    entry: Mapping[str, Any],
    *,
    entry_id: str,
    label: str,
) -> list[str]:
    """Require ``#<digits>`` pull request refs and hexadecimal merge SHAs when recorded."""
    errors: list[str] = []
    pr_ref = entry.get("pr_ref")
    pr_text = pr_ref.strip() if isinstance(pr_ref, str) else ""
    if _PR_REF_PATTERN.fullmatch(pr_text) is None:
        errors.append(f"{label} ({entry_id}): pr_ref must match '#<digits>'")
    merged_commit = entry.get("merged_commit")
    if "merged_commit" in entry and merged_commit is not None:
        commit_text = merged_commit.strip() if isinstance(merged_commit, str) else ""
        if _MERGED_COMMIT_PATTERN.fullmatch(commit_text) is None:
            errors.append(
                f"{label} ({entry_id}): merged_commit must be a hexadecimal SHA "
                "of 7 to 64 characters"
            )
    return errors


def validate_roadmap_archiving(  # noqa: PLR0913
    base_dir: Path = Path("."),
    *,
    archive_policy: Mapping[str, Any] | None = None,
    roadmap_path: Path | None = None,
    completed_roadmap_path: Path | None = None,
    roadmap_schema_path: Path | None = None,
    completed_schema_path: Path | None = None,
) -> list[str]:
    """Enforce active-vs-completed roadmap separation, schema validity, and slice provenance."""
    cfg = _resolve_archive_policy(
        base_dir,
        archive_policy=archive_policy,
        roadmap_path=roadmap_path,
        completed_roadmap_path=completed_roadmap_path,
        roadmap_schema_path=roadmap_schema_path,
        completed_schema_path=completed_schema_path,
    )
    active_entries, errors = _load_and_validate_archive_store(
        cfg["active_path"], cfg["active_schema"], cfg["active_key"], "roadmap.json"
    )
    completed_entries, comp_errors = _load_and_validate_archive_store(
        cfg["completed_path"],
        cfg["completed_schema"],
        cfg["completed_key"],
        "roadmap_completed.json",
    )
    errors.extend(comp_errors)

    active_by_id, active_entry_errors = _index_and_check_archive_entries(
        active_entries,
        id_field=cfg["id_field"],
        completed_status=cfg["completed_status"],
        expect_completed=False,
        label="roadmap.json",
    )
    completed_by_id, comp_entry_errors = _index_and_check_archive_entries(
        completed_entries,
        id_field=cfg["id_field"],
        completed_status=cfg["completed_status"],
        expect_completed=True,
        label="roadmap_completed.json",
    )
    errors.extend(active_entry_errors)
    errors.extend(comp_entry_errors)

    duplicates = sorted(set(active_by_id) & set(completed_by_id))
    for dup_id in duplicates:
        errors.append(
            f"roadmap_archiving: duplicate {cfg['id_field']} {dup_id!r} present in both "
            "roadmap.json and roadmap_completed.json"
        )

    errors.extend(_check_cross_store_dependencies(active_by_id, completed_by_id))
    errors.extend(validate_roadmap_slice_contracts(active_entries, label="roadmap.json"))
    errors.extend(
        validate_roadmap_slice_contracts(completed_entries, label="roadmap_completed.json")
    )
    active_raw, _ = _read_json_dict(cfg["active_path"])
    if isinstance(active_raw, Mapping) and "prioritization_policy" in active_raw:
        raw_policy = active_raw.get("prioritization_policy")
        if isinstance(raw_policy, Mapping):
            errors.extend(validate_roadmap_prioritization_policy(raw_policy, active_entries))
    return errors
