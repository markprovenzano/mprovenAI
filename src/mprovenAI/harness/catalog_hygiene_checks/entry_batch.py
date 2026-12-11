"""Batch validation for catalog entry onboarding records."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks.entry_onboarding import (
    _validate_single_onboarding_entry,
)


def _collect_batch_context(
    records: Sequence[Any],
) -> tuple[dict[str, list[Mapping[str, Any]]], set[str], list[str]]:
    """Collect batch sibling entries and detect duplicate (target_catalog, entry_id) keys."""
    by_catalog: dict[str, list[Mapping[str, Any]]] = {}
    batch_tools: set[str] = set()
    seen_pairs: set[tuple[str, str]] = set()
    dup_errors: list[str] = []
    for index, record in enumerate(records):
        if not isinstance(record, Mapping):
            continue
        catalog = str(record.get("target_catalog", "")).strip()
        entry_id = str(record.get("entry_id", "")).strip()
        payload = record.get("entry_payload")
        if catalog and entry_id:
            pair = (catalog, entry_id)
            if pair in seen_pairs:
                dup_errors.append(f"batch[{index}]: duplicate ({catalog}, {entry_id}) in batch")
            else:
                seen_pairs.add(pair)
        if catalog and isinstance(payload, Mapping):
            by_catalog.setdefault(catalog, []).append(payload)
            if catalog == "tools.json" and entry_id:
                batch_tools.add(entry_id)
    return by_catalog, batch_tools, dup_errors


def _sibling_entries_for_record(
    record: Any,
    by_catalog: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, list[Mapping[str, Any]]]:
    """Return batch sibling entries excluding the record's own payload."""
    if not isinstance(record, Mapping):
        return {}
    own_payload = record.get("entry_payload")
    return {
        cat: [item for item in items if item is not own_payload]
        for cat, items in by_catalog.items()
    }


def validate_catalog_entry_onboarding_batch(
    records: Sequence[Any],
    *,
    base_dir: Path = Path("."),
    meta_path: Path | None = None,
    schema_path: Path | None = None,
) -> dict[str, Any]:
    """Validate a multi-entry batch of candidate models, tools, skills, and secret adapters."""
    if not records:
        return {
            "status": "blocked",
            "validated_count": 0,
            "blocked_count": 0,
            "results": [],
            "errors": ["entry_onboarding_batch: records must be non-empty"],
        }

    by_catalog, batch_tools, batch_errors = _collect_batch_context(records)
    results: list[dict[str, Any]] = []
    validated_count = 0
    blocked_count = 0
    all_errors = list(batch_errors)

    for index, record in enumerate(records):
        is_map = isinstance(record, Mapping)
        catalog = str(record.get("target_catalog", "")).strip() if is_map else ""
        entry_id = str(record.get("entry_id", "")).strip() if is_map else ""
        outcome = _validate_single_onboarding_entry(
            record,
            base_dir=base_dir,
            meta_path=meta_path,
            schema_path=schema_path,
            extra_entries_by_catalog=_sibling_entries_for_record(record, by_catalog),
            extra_known_tools=batch_tools,
        )
        results.append({"index": index, "target_catalog": catalog, "entry_id": entry_id, **outcome})
        if outcome["status"] == "validated":
            validated_count += 1
        else:
            blocked_count += 1
            all_errors.extend(outcome["errors"])

    return {
        "status": "validated" if not all_errors else "blocked",
        "validated_count": validated_count,
        "blocked_count": blocked_count,
        "results": results,
        "errors": all_errors,
    }
