"""Shared JSON, registry, and catalog-id loaders for hygiene checks."""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks import (
    DEFAULT_PROTECTED_RETENTION_CLASSES,
    META_CATALOG_PATH,
    ROADMAP_CATALOG_PATH,
    ROADMAP_COMPLETED_CATALOG_PATH,
)
from mprovenAI.harness.catalog_hygiene_checks.shard_loader import (
    discover_catalog_paths,
    iter_catalog_source_files,
    load_catalog_payload,
)
from mprovenAI.harness.code_checks import scan_text_for_secrets
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.validate import load_schema

__all__ = [
    "discover_catalog_paths",
    "iter_catalog_source_files",
    "load_catalog_payload",
    "load_catalog_registry",
    "load_roadmap_slices",
]


def _read_json_dict(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Defensively load a UTF-8 JSON object from a single file or domain shard folder."""
    return load_catalog_payload(path)


def load_catalog_registry(
    meta_path: Path = META_CATALOG_PATH,
) -> tuple[dict[str, dict[str, Any]], set[str], list[str]]:
    """Load the authoritative catalog registry and protected retention classes from meta.json."""
    data, err = _read_json_dict(meta_path)
    if err is not None or data is None:
        return {}, set(DEFAULT_PROTECTED_RETENTION_CLASSES), [err or f"unable to read {meta_path}"]

    raw_protected = data.get("protected_retention_classes")
    protected = (
        {str(item).strip() for item in raw_protected if isinstance(item, str) and item.strip()}
        if isinstance(raw_protected, list) and raw_protected
        else set(DEFAULT_PROTECTED_RETENTION_CLASSES)
    )

    raw_registry = data.get("catalog_registry")
    if not isinstance(raw_registry, list):
        return {}, protected, [f"{meta_path}: missing or invalid 'catalog_registry' array"]

    registry: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for index, entry in enumerate(raw_registry):
        if not isinstance(entry, dict):
            errors.append(f"{meta_path}: catalog_registry[{index}] expected JSON object")
            continue
        catalog_file = str(entry.get("catalog_file", "")).strip()
        if not catalog_file:
            errors.append(f"{meta_path}: catalog_registry[{index}] missing catalog_file")
            continue
        if catalog_file in registry:
            errors.append(f"{meta_path}: duplicate catalog_registry entry {catalog_file!r}")
            continue
        registry[catalog_file] = entry
    return registry, protected, errors


def _validate_strict_schema_file(schema_path: Path, label: str) -> list[str]:
    """Confirm a catalog schema file exists and declares Draft 2020-12 strict validation."""
    if not schema_path.is_file():
        return [f"{label}: schema file missing ({schema_path})"]
    try:
        schema = load_schema(schema_path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return [f"{label}: invalid JSON schema ({schema_path}): {exc}"]
    errors: list[str] = []
    if schema.get("$schema") != "https://json-schema.org/draft/2020-12/schema":
        errors.append(f"{label}: schema requires Draft 2020-12 $schema declaration")
    if schema.get("additionalProperties") is not False:
        errors.append(f"{label}: schema requires additionalProperties=false at root")
    return errors


def _check_text_hygiene(label: str, payload: Any) -> list[str]:
    """Run positive-framing, stateful-drift, and secret-scan checks on serialized JSON."""
    serialized = json.dumps(payload, sort_keys=True)
    errors: list[str] = []
    framing = negative_framing_detector(serialized)
    if framing:
        errors.append(f"{label}: negative framing hits {framing}")
    drift = stateful_drift_detector(serialized)
    if drift:
        errors.append(f"{label}: stateful drift hits {drift}")
    secrets = scan_text_for_secrets(serialized)
    if secrets:
        errors.append(f"{label}: secret scan hits {secrets}")
    return errors


def _load_secret_adapters_map(base_dir: Path) -> tuple[dict[str, Mapping[str, Any]], list[str]]:
    """Load cataloged secret adapters keyed by ``id`` from ``catalogs/secrets.json``."""
    secrets_data, sec_err = _read_json_dict(base_dir / "catalogs" / "secrets.json")
    if sec_err is not None or secrets_data is None:
        return {}, [sec_err or "secrets catalog unavailable"]
    adapters = {
        str(item["id"]).strip(): item
        for item in secrets_data.get("adapters", [])
        if isinstance(item, Mapping) and isinstance(item.get("id"), str) and item["id"].strip()
    }
    return adapters, []


def _load_gates_schema_map(gates_path: Path) -> dict[str, str]:
    """Load catalog_integrity_check schema_map from catalogs/gates.json."""
    data, err = _read_json_dict(gates_path)
    if err is not None or data is None:
        return {}
    for gate in data.get("gates", []):
        if isinstance(gate, Mapping) and gate.get("check_id") == "catalog_integrity_check":
            raw_map = gate.get("schema_map")
            if isinstance(raw_map, Mapping):
                return {str(k): str(v) for k, v in raw_map.items()}
    return {}


def _read_slice_array(path: Path, key: str) -> tuple[list[dict[str, Any]], str | None]:
    """Defensively read one roadmap slice array from a JSON catalog file."""
    data, err = _read_json_dict(path)
    if err is not None or data is None:
        return [], err or f"missing catalog: {path}"
    raw = data.get(key)
    if not isinstance(raw, list):
        return [], f"{path}: missing or invalid {key!r} array"
    return [item for item in raw if isinstance(item, dict)], None


def load_roadmap_slices(
    base_dir: Path = Path("."),
    *,
    roadmap_path: Path | None = None,
    completed_roadmap_path: Path | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Defensively load forward active/planned slices and archived completed slices."""
    active_slices, active_err = _read_slice_array(
        roadmap_path or (base_dir / ROADMAP_CATALOG_PATH),
        "slices",
    )
    completed_slices, completed_err = _read_slice_array(
        completed_roadmap_path or (base_dir / ROADMAP_COMPLETED_CATALOG_PATH),
        "completed_slices",
    )
    errors = [err for err in (active_err, completed_err) if err is not None]
    if errors:
        return [], [], errors
    return active_slices, completed_slices, []


def _load_catalog_entry_ids(
    base_dir: Path,
    registry: Mapping[str, Mapping[str, Any]],
    catalog_file: str,
) -> set[str]:
    """Return the set of unique entry IDs present in a registered catalog file."""
    reg = registry.get(catalog_file)
    if not isinstance(reg, Mapping):
        return set()
    coll_key = reg.get("collection_key")
    id_field = reg.get("entry_id_field")
    if not isinstance(coll_key, str) or not isinstance(id_field, str):
        return set()
    data, err = _read_json_dict(base_dir / "catalogs" / catalog_file)
    if err is not None or data is None:
        return set()
    entries = data.get(coll_key, [])
    if not isinstance(entries, list):
        return set()
    return {
        str(item[id_field]).strip()
        for item in entries
        if isinstance(item, Mapping)
        and isinstance(item.get(id_field), str)
        and item[id_field].strip()
    }


def _schema_item_properties(base_dir: Path, schema_rel: str, coll_key: str) -> set[str]:
    """Return top-level property keys declared on ``properties[coll_key].items``."""
    schema_data, schema_err = _read_json_dict(base_dir / schema_rel)
    if schema_err is not None or schema_data is None:
        return set()
    coll_schema = schema_data.get("properties", {}).get(coll_key, {})
    items = coll_schema.get("items", {}) if isinstance(coll_schema, Mapping) else {}
    props = items.get("properties", {}) if isinstance(items, Mapping) else {}
    return set(props) if isinstance(props, Mapping) else set()
