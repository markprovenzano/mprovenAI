"""Planning, validation, and idempotent atomic persistence for model companion catalogs."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.ingest_parts.companion_shards import (
    MODEL_CAPABILITIES_CATALOG,
    ONBOARDING_PROFILES_CATALOG,
    atomic_write_compact_json,
    dump_compact_json,
    select_capability_shard,
    select_onboarding_profile_shard,
)
from adapters.ingest_parts.companion_synth import (
    synthesize_model_capability_record,
    synthesize_model_onboarding_profile,
)
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.runtime_policy import scan_payload_sensitive_data
from mprovenAI.harness.validate import load_schema, validate_payload

_dump_compact_json = dump_compact_json
_atomic_write_compact_json = atomic_write_compact_json


def _validate_companion_record(
    workspace_root: Path,
    catalog_file: str,
    collection_key: str,
    record: Mapping[str, Any],
) -> list[str]:
    """Validate one synthesized companion record against its Draft 2020-12 schema and hygiene."""
    schema_path = workspace_root / "catalogs" / "schemas" / catalog_file
    if not schema_path.is_file():
        return [f"Companion schema missing on disk: {schema_path}"]
    schema_errs = validate_payload({collection_key: [dict(record)]}, load_schema(schema_path))
    errors = [f"{catalog_file}: {err}" for err in schema_errs]
    serialized = json.dumps(record, sort_keys=True)
    if framing := negative_framing_detector(serialized):
        errors.append(f"{catalog_file}: negative framing hits {framing}")
    if drift := stateful_drift_detector(serialized):
        errors.append(f"{catalog_file}: stateful drift hits {drift}")
    if sensitive := scan_payload_sensitive_data(record, check_pii=True):
        errors.append(f"{catalog_file}: unredacted sensitive data {sorted(set(sensitive))}")
    return errors


def _load_existing_companion_keys(
    workspace_root: Path,
) -> tuple[set[str], set[tuple[str, str]], set[str], list[str]]:
    """Read existing companion identifiers from disk so planning stays idempotent."""
    errors: list[str] = []
    cap_data, cap_err = load_catalog_payload(
        workspace_root / "catalogs" / MODEL_CAPABILITIES_CATALOG
    )
    prof_data, prof_err = load_catalog_payload(
        workspace_root / "catalogs" / ONBOARDING_PROFILES_CATALOG
    )
    cap_rows: list[Any] = []
    if cap_err or not isinstance(cap_data, Mapping):
        errors.append(cap_err or f"Unable to load {MODEL_CAPABILITIES_CATALOG}.")
    else:
        cap_rows = list(cap_data.get("model_capabilities", []))
    prof_rows: list[Any] = []
    if prof_err or not isinstance(prof_data, Mapping):
        errors.append(prof_err or f"Unable to load {ONBOARDING_PROFILES_CATALOG}.")
    else:
        prof_rows = list(prof_data.get("profiles", []))

    cap_ids = {
        str(item.get("model_id") or "").strip()
        for item in cap_rows
        if isinstance(item, Mapping) and str(item.get("model_id") or "").strip()
    }
    prof_keys = {
        (str(item.get("entity_catalog") or "").strip(), str(item.get("entity_id") or "").strip())
        for item in prof_rows
        if isinstance(item, Mapping)
    }
    prof_ids = {
        str(item.get("profile_id") or "").strip()
        for item in prof_rows
        if isinstance(item, Mapping) and str(item.get("profile_id") or "").strip()
    }
    return cap_ids, prof_keys, prof_ids, errors


def _plan_one_model_companions(
    workspace_root: Path,
    entry: Mapping[str, Any],
    *,
    cap_ids: set[str],
    prof_keys: set[tuple[str, str]],
    prof_ids: set[str],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, list[str]]:
    """Synthesize and validate missing companion entries for one accepted model entry."""
    model_id = str(entry.get("model_id") or "").strip()
    errors: list[str] = []
    cap_rec: dict[str, Any] | None = None
    prof_rec: dict[str, Any] | None = None
    if model_id not in cap_ids:
        cap_rec = synthesize_model_capability_record(entry)
        errors.extend(
            _validate_companion_record(
                workspace_root, MODEL_CAPABILITIES_CATALOG, "model_capabilities", cap_rec
            )
        )
        cap_ids.add(model_id)
    profile_id = f"models:{model_id}"
    if ("models.json", model_id) not in prof_keys and profile_id not in prof_ids:
        prof_rec = synthesize_model_onboarding_profile(entry)
        errors.extend(
            _validate_companion_record(
                workspace_root, ONBOARDING_PROFILES_CATALOG, "profiles", prof_rec
            )
        )
        prof_keys.add(("models.json", model_id))
        prof_ids.add(profile_id)
    return cap_rec, prof_rec, errors


def _extract_unique_model_entries(accepted: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return unique accepted model entries in order, keyed by non-empty ``model_id``."""
    unique: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in accepted:
        if str(item.get("entity_type") or "") != "models":
            continue
        raw_entry = item.get("entry")
        if not isinstance(raw_entry, Mapping):
            continue
        model_id = str(raw_entry.get("model_id") or "").strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        unique.append(dict(raw_entry))
    return unique


def plan_model_companion_additions(
    workspace_root: Path,
    accepted: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    """Synthesize and validate missing companion records for accepted model candidates."""
    model_entries = _extract_unique_model_entries(accepted)
    if not model_entries:
        return {}, []

    cap_ids, prof_keys, prof_ids, errors = _load_existing_companion_keys(workspace_root)
    if errors:
        return {}, errors

    planned_caps: list[dict[str, Any]] = []
    planned_profs: list[dict[str, Any]] = []
    for entry in model_entries:
        cap_rec, prof_rec, item_errs = _plan_one_model_companions(
            workspace_root, entry, cap_ids=cap_ids, prof_keys=prof_keys, prof_ids=prof_ids
        )
        errors.extend(item_errs)
        if cap_rec is not None:
            planned_caps.append(cap_rec)
        if prof_rec is not None:
            planned_profs.append(prof_rec)

    plan: dict[str, list[dict[str, Any]]] = {}
    if planned_caps:
        plan[MODEL_CAPABILITIES_CATALOG] = planned_caps
    if planned_profs:
        plan[ONBOARDING_PROFILES_CATALOG] = planned_profs
    return plan, errors


def summarize_planned_companions(
    plan: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, list[str]]:
    """Build a compact report mapping companion catalog filename to planned entry IDs."""
    summary: dict[str, list[str]] = {}
    if caps := plan.get(MODEL_CAPABILITIES_CATALOG, ()):
        summary[MODEL_CAPABILITIES_CATALOG] = [str(item["model_id"]) for item in caps]
    if profs := plan.get(ONBOARDING_PROFILES_CATALOG, ()):
        summary[ONBOARDING_PROFILES_CATALOG] = [str(item["profile_id"]) for item in profs]
    return summary


def _load_shard_doc(path: Path, collection_key: str) -> dict[str, Any]:
    """Load an existing shard JSON document or initialize an empty collection."""
    if not path.is_file():
        return {collection_key: []}
    parsed = json.loads(path.read_text(encoding="utf-8"))
    return dict(parsed) if isinstance(parsed, Mapping) else {collection_key: []}


def _append_missing_capabilities(
    workspace_root: Path, additions: Sequence[Mapping[str, Any]]
) -> list[str]:
    """Append missing ``model_capabilities`` rows into domain shards and return written paths."""
    cap_ids, _prof_keys, _prof_ids, errors = _load_existing_companion_keys(workspace_root)
    if errors:
        return []
    to_add: list[dict[str, Any]] = []
    for rec in additions:
        mid = str(rec.get("model_id") or "").strip()
        if mid and mid not in cap_ids:
            cap_ids.add(mid)
            to_add.append(dict(rec))
    if not to_add:
        return []
    by_shard: dict[Path, list[dict[str, Any]]] = {}
    extra_lines: dict[Path, int] = {}
    extra_entries: dict[Path, int] = {}
    for rec in to_add:
        target = select_capability_shard(
            workspace_root,
            rec,
            projected_lines_by_path=extra_lines,
            projected_entries_by_path=extra_entries,
        )
        by_shard.setdefault(target, []).append(rec)
        extra_lines[target] = extra_lines.get(target, 0) + len(dump_compact_json(rec).splitlines())
        extra_entries[target] = extra_entries.get(target, 0) + 1
    written: list[str] = []
    for shard_path, records in by_shard.items():
        doc = _load_shard_doc(shard_path, "model_capabilities")
        existing = list(doc.get("model_capabilities", []))
        atomic_write_compact_json(shard_path, {**doc, "model_capabilities": [*existing, *records]})
        written.append(shard_path.relative_to(workspace_root).as_posix())
    return written


def _append_missing_profiles(
    workspace_root: Path, additions: Sequence[Mapping[str, Any]]
) -> list[str]:
    """Append missing ``onboarding_profiles`` rows into domain shards and return written paths."""
    _cap_ids, prof_keys, prof_ids, errors = _load_existing_companion_keys(workspace_root)
    if errors:
        return []
    to_add: list[dict[str, Any]] = []
    for rec in additions:
        key = (
            str(rec.get("entity_catalog") or "").strip(),
            str(rec.get("entity_id") or "").strip(),
        )
        pid = str(rec.get("profile_id") or "").strip()
        if pid and key not in prof_keys and pid not in prof_ids:
            prof_keys.add(key)
            prof_ids.add(pid)
            to_add.append(dict(rec))
    if not to_add:
        return []
    by_shard: dict[Path, list[dict[str, Any]]] = {}
    extra_lines: dict[Path, int] = {}
    extra_entries: dict[Path, int] = {}
    for rec in to_add:
        target = select_onboarding_profile_shard(
            workspace_root,
            rec,
            projected_lines_by_path=extra_lines,
            projected_entries_by_path=extra_entries,
        )
        by_shard.setdefault(target, []).append(rec)
        extra_lines[target] = extra_lines.get(target, 0) + len(dump_compact_json(rec).splitlines())
        extra_entries[target] = extra_entries.get(target, 0) + 1
    written: list[str] = []
    for shard_path, records in by_shard.items():
        doc = _load_shard_doc(shard_path, "profiles")
        existing = list(doc.get("profiles", []))
        atomic_write_compact_json(shard_path, {**doc, "profiles": [*existing, *records]})
        written.append(shard_path.relative_to(workspace_root).as_posix())
    return written


def write_model_companions_atomically(
    workspace_root: Path,
    plan: Mapping[str, Sequence[Mapping[str, Any]]],
) -> list[str]:
    """Atomically append missing synthesized companion records into companion shards."""
    written: list[str] = []
    if cap_additions := plan.get(MODEL_CAPABILITIES_CATALOG, ()):
        written.extend(_append_missing_capabilities(workspace_root, cap_additions))
    if prof_additions := plan.get(ONBOARDING_PROFILES_CATALOG, ()):
        written.extend(_append_missing_profiles(workspace_root, prof_additions))
    return written


__all__ = [
    "MODEL_CAPABILITIES_CATALOG",
    "ONBOARDING_PROFILES_CATALOG",
    "plan_model_companion_additions",
    "select_capability_shard",
    "select_onboarding_profile_shard",
    "summarize_planned_companions",
    "synthesize_model_capability_record",
    "synthesize_model_onboarding_profile",
    "write_model_companions_atomically",
]
