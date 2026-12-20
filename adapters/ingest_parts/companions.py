"""Planning, validation, and idempotent atomic persistence for model companion catalogs."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.ingest_parts.companion_synth import (
    synthesize_model_capability_record,
    synthesize_model_onboarding_profile,
)
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.runtime_policy import scan_payload_sensitive_data
from mprovenAI.harness.validate import load_schema, validate_payload

MODEL_CAPABILITIES_CATALOG = "model_capabilities.json"
ONBOARDING_PROFILES_CATALOG = "onboarding_profiles.json"
_MAX_INLINE_LIST_CHARS = 108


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


def _is_scalar_json(item: Any) -> bool:
    """Return True for JSON primitive values."""
    return isinstance(item, str | int | float | bool) or item is None


def _dump_compact_list(items: list[Any], indent: int) -> str:
    """Serialize a JSON list inline when short and scalar-only, else multi-line."""
    if not items:
        return "[]"
    if all(_is_scalar_json(item) for item in items):
        inline = "[" + ", ".join(json.dumps(item, ensure_ascii=False) for item in items) + "]"
        if len(inline) <= _MAX_INLINE_LIST_CHARS:
            return inline
    pad, inner = " " * indent, " " * (indent + 2)
    rendered = [f"{inner}{_dump_compact_json(item, indent + 2)}" for item in items]
    return "[\n" + ",\n".join(rendered) + f"\n{pad}]"


def _dump_compact_json(value: Any, indent: int = 0) -> str:
    """Serialize JSON with 2-space indent while keeping short scalar arrays on one line."""
    if isinstance(value, list):
        return _dump_compact_list(value, indent)
    if isinstance(value, dict):
        if not value:
            return "{}"
        pad, inner = " " * indent, " " * (indent + 2)
        entries = [
            f"{inner}{json.dumps(str(k), ensure_ascii=False)}: {_dump_compact_json(v, indent + 2)}"
            for k, v in value.items()
        ]
        return "{\n" + ",\n".join(entries) + f"\n{pad}" + "}"
    return json.dumps(value, ensure_ascii=False)


def _atomic_write_compact_json(target_path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write compact-formatted UTF-8 JSON to ``target_path``."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = _dump_compact_json(dict(payload)) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".ingest_", suffix=".tmp", dir=str(target_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized)
        os.replace(tmp_path, target_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _append_missing_capabilities(
    workspace_root: Path, additions: Sequence[Mapping[str, Any]]
) -> str | None:
    """Append missing ``model_capabilities`` rows atomically and return relative path if written."""
    cap_path = workspace_root / "catalogs" / MODEL_CAPABILITIES_CATALOG
    cap_doc = json.loads(cap_path.read_text(encoding="utf-8"))
    existing = list(cap_doc.get("model_capabilities", []))
    existing_ids = {
        str(item.get("model_id") or "").strip() for item in existing if isinstance(item, Mapping)
    }
    to_add = [dict(rec) for rec in additions if str(rec["model_id"]) not in existing_ids]
    if not to_add:
        return None
    _atomic_write_compact_json(cap_path, {**cap_doc, "model_capabilities": [*existing, *to_add]})
    return cap_path.relative_to(workspace_root).as_posix()


def _append_missing_profiles(
    workspace_root: Path, additions: Sequence[Mapping[str, Any]]
) -> str | None:
    """Append missing onboarding_profiles rows atomically and return path if written."""
    prof_path = workspace_root / "catalogs" / ONBOARDING_PROFILES_CATALOG
    prof_doc = json.loads(prof_path.read_text(encoding="utf-8"))
    existing = list(prof_doc.get("profiles", []))
    existing_keys = {
        (str(item.get("entity_catalog") or "").strip(), str(item.get("entity_id") or "").strip())
        for item in existing
        if isinstance(item, Mapping)
    }
    existing_pids = {
        str(item.get("profile_id") or "").strip() for item in existing if isinstance(item, Mapping)
    }
    to_add = [
        dict(rec)
        for rec in additions
        if (str(rec["entity_catalog"]), str(rec["entity_id"])) not in existing_keys
        and str(rec["profile_id"]) not in existing_pids
    ]
    if not to_add:
        return None
    _atomic_write_compact_json(prof_path, {**prof_doc, "profiles": [*existing, *to_add]})
    return prof_path.relative_to(workspace_root).as_posix()


def write_model_companions_atomically(
    workspace_root: Path,
    plan: Mapping[str, Sequence[Mapping[str, Any]]],
) -> list[str]:
    """Atomically append missing synthesized companion records into companion catalogs."""
    written: list[str] = []
    if (cap_additions := plan.get(MODEL_CAPABILITIES_CATALOG, ())) and (
        rel := _append_missing_capabilities(workspace_root, cap_additions)
    ):
        written.append(rel)
    if (prof_additions := plan.get(ONBOARDING_PROFILES_CATALOG, ())) and (
        rel := _append_missing_profiles(workspace_root, prof_additions)
    ):
        written.append(rel)
    return written


__all__ = [
    "MODEL_CAPABILITIES_CATALOG",
    "ONBOARDING_PROFILES_CATALOG",
    "plan_model_companion_additions",
    "summarize_planned_companions",
    "synthesize_model_capability_record",
    "synthesize_model_onboarding_profile",
    "write_model_companions_atomically",
]
