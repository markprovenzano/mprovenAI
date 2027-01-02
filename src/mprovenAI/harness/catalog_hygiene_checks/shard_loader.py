"""Generic folder-capable JSON catalog loader for single files and domain shard directories."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

RESERVED_CATALOG_SUBDIRS: frozenset[str] = frozenset({"schemas"})


def _resolve_catalog_target(catalog_path: Path) -> tuple[str, Path | None]:
    """Resolve ``catalog_path`` to a single file, a shard directory, or missing."""
    if catalog_path.is_file():
        return "file", catalog_path
    if catalog_path.is_dir():
        return "dir", catalog_path
    if catalog_path.suffix == ".json":
        stem_dir = catalog_path.with_suffix("")
        if stem_dir.is_dir():
            return "dir", stem_dir
    return "missing", None


def iter_catalog_source_files(catalog_path: Path) -> list[Path]:
    """Return sorted concrete JSON source files backing a single-file or folder catalog."""
    kind, target = _resolve_catalog_target(catalog_path)
    if kind == "file" and target is not None:
        return [target]
    if kind == "dir" and target is not None:
        return sorted((p for p in target.glob("*.json") if p.is_file()), key=lambda p: p.name)
    return []


def discover_catalog_paths(catalogs_dir: Path) -> list[tuple[str, Path]]:
    """Return sorted ``(canonical_name, target_path)`` pairs for files and shard folders."""
    if not catalogs_dir.is_dir():
        return []
    discovered = {
        p.name: p for p in sorted(catalogs_dir.glob("*.json"), key=lambda p: p.name) if p.is_file()
    }
    for entry in sorted(catalogs_dir.iterdir(), key=lambda p: p.name):
        if (
            entry.is_dir()
            and entry.name not in RESERVED_CATALOG_SUBDIRS
            and not entry.name.startswith((".", "_"))
        ):
            discovered.setdefault(f"{entry.name}.json", entry)
    return sorted(discovered.items(), key=lambda item: item[0])


def _read_single_json_object(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Defensively read one UTF-8 JSON object file from disk."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"malformed JSON ({path}): {exc}"
    if not isinstance(data, dict):
        return None, f"expected JSON object at root ({path})"
    return data, None


def _non_blank_str(value: Any) -> str | None:
    """Return a stripped non-blank string or None."""
    return value.strip() if isinstance(value, str) and value.strip() else None


def _lookup_registry_hints(
    target_dir: Path,
    meta_path: Path | None,
) -> tuple[str | None, str | None, Path | None]:
    """Derive ``(collection_key, entry_id_field, schema_path)`` from sibling ``meta.json``."""
    resolved_meta = meta_path or (target_dir.parent / "meta.json")
    if not resolved_meta.is_file():
        return None, None, None
    meta_data, err = _read_single_json_object(resolved_meta)
    if err is not None or meta_data is None:
        return None, None, None
    canonical = f"{target_dir.name}.json"
    raw_registry = meta_data.get("catalog_registry")
    if not isinstance(raw_registry, list):
        return None, None, None
    for item in raw_registry:
        if not isinstance(item, Mapping):
            continue
        if _non_blank_str(item.get("catalog_file")) != canonical:
            continue
        schema_rel = _non_blank_str(item.get("schema_path"))
        schema_file = target_dir.parent.parent / schema_rel if schema_rel is not None else None
        return (
            _non_blank_str(item.get("collection_key")),
            _non_blank_str(item.get("entry_id_field")),
            schema_file,
        )
    return None, None, None


def _schema_id_field(item_schema: Mapping[str, Any]) -> str | None:
    """Derive an entity identifier field name from an array item JSON schema."""
    required = item_schema.get("required")
    candidates = (
        [str(name).strip() for name in required if isinstance(name, str)]
        if isinstance(required, list)
        else []
    )
    if "id" in candidates:
        return "id"
    for name in candidates:
        if name.endswith("_id"):
            return name
    return None


def _is_object_array_schema(spec: Any) -> bool:
    """Return True when a JSON Schema property declares an array of objects."""
    if not isinstance(spec, Mapping) or spec.get("type") != "array":
        return False
    items = spec.get("items")
    return isinstance(items, Mapping) and items.get("type") == "object"


def _schema_collection_key(props: Mapping[str, Any]) -> str | None:
    """Return the unique array-of-objects property name from schema properties, if any."""
    array_keys = [str(key) for key, spec in props.items() if _is_object_array_schema(spec)]
    return array_keys[0] if len(array_keys) == 1 else None


def _lookup_schema_hints(
    target_dir: Path,
    schema_path: Path | None,
    collection_key: str | None,
) -> tuple[str | None, str | None]:
    """Derive ``(collection_key, entry_id_field)`` from a sibling Draft 2020-12 schema."""
    candidate_schema = (
        schema_path
        if schema_path is not None and schema_path.is_file()
        else target_dir.parent / "schemas" / f"{target_dir.name}.json"
    )
    if not candidate_schema.is_file():
        return collection_key, None
    schema_data, err = _read_single_json_object(candidate_schema)
    props = schema_data.get("properties") if err is None and schema_data is not None else None
    if not isinstance(props, Mapping):
        return collection_key, None

    resolved_key = collection_key or _schema_collection_key(props)
    if resolved_key is None:
        return None, None
    coll_spec = props.get(resolved_key)
    item_schema = coll_spec.get("items") if isinstance(coll_spec, Mapping) else None
    id_field = _schema_id_field(item_schema) if isinstance(item_schema, Mapping) else None
    return resolved_key, id_field


def _infer_collection_key_from_shard(
    shard: Mapping[str, Any],
    shard_path: Path,
) -> tuple[str | None, str | None]:
    """Infer the unique top-level collection list key from the first parsed shard."""
    list_keys = [key for key, value in shard.items() if isinstance(value, list)]
    if len(list_keys) == 1:
        return list_keys[0], None
    object_list_keys = [
        key
        for key in list_keys
        if shard[key] and all(isinstance(item, Mapping) for item in shard[key])
    ]
    if len(object_list_keys) == 1:
        return object_list_keys[0], None
    return None, (
        f"{shard_path}: expected one top-level collection array key, found {sorted(list_keys)}"
    )


def _common_non_blank_keys(dict_entries: Sequence[Mapping[str, Any]]) -> list[str]:
    """Return key names carrying non-blank strings across every entry mapping."""
    return [
        str(key)
        for key in dict_entries[0]
        if all(_non_blank_str(entry.get(key)) is not None for entry in dict_entries)
    ]


def _infer_entry_id_field(collection_key: str, entries: Sequence[Any]) -> str | None:
    """Infer a shared string entity identifier field across merged shard entries."""
    dict_entries = [item for item in entries if isinstance(item, Mapping)]
    if not dict_entries:
        return None
    common_keys = _common_non_blank_keys(dict_entries)
    singular = collection_key[:-1] if collection_key.endswith("s") else collection_key
    for candidate in (f"{singular}_id", "id"):
        if candidate in common_keys:
            return candidate
    return next((key for key in common_keys if key.endswith("_id")), None)


def _merge_shard_metadata(
    merged_meta: dict[str, Any],
    shard: Mapping[str, Any],
    collection_key: str,
    shard_path: Path,
) -> str | None:
    """Merge non-collection top-level metadata keys, failing closed on conflicting values."""
    for key, value in shard.items():
        if key == collection_key:
            continue
        if key not in merged_meta:
            merged_meta[key] = value
            continue
        if json.dumps(merged_meta[key], sort_keys=True) != json.dumps(value, sort_keys=True):
            return f"{shard_path}: conflicting top-level metadata key {key!r}"
    return None


def _collect_shard_entries(
    shard_entries: Sequence[Any],
    shard_name: str,
    id_field: str | None,
    seen_ids: dict[str, str],
) -> tuple[list[Any], str | None]:
    """Validate unique entity identifiers across shards and return entries in shard order."""
    collected: list[Any] = []
    for item in shard_entries:
        if id_field is not None and isinstance(item, Mapping):
            entry_id = _non_blank_str(item.get(id_field))
            if entry_id is not None:
                previous = seen_ids.get(entry_id)
                if previous is not None:
                    return [], (
                        f"{shard_name}: duplicate {id_field} {entry_id!r} "
                        f"already defined in {previous}"
                    )
                seen_ids[entry_id] = shard_name
        collected.append(item)
    return collected, None


def _parse_directory_shards(
    target_dir: Path,
) -> tuple[list[tuple[Path, dict[str, Any]]], str | None]:
    """Read and parse all sorted ``*.json`` shard files inside ``target_dir``."""
    shard_files = sorted(
        (p for p in target_dir.glob("*.json") if p.is_file()),
        key=lambda p: p.name,
    )
    if not shard_files:
        return [], f"catalog shard directory empty: {target_dir}"
    parsed: list[tuple[Path, dict[str, Any]]] = []
    for shard_path in shard_files:
        data, err = _read_single_json_object(shard_path)
        if err is not None or data is None:
            return [], err or f"unable to read shard {shard_path}"
        parsed.append((shard_path, data))
    return parsed, None


def _resolve_shard_keys(
    target_dir: Path,
    first_shard: tuple[Path, dict[str, Any]],
    *,
    collection_key: str | None,
    entry_id_field: str | None,
    meta_path: Path | None,
) -> tuple[str | None, str | None, str | None]:
    """Resolve ``(collection_key, entry_id_field, error)`` generically from metadata or schema."""
    reg_coll, reg_id, schema_path = _lookup_registry_hints(target_dir, meta_path)
    resolved_coll = collection_key or reg_coll
    resolved_id = entry_id_field or reg_id
    if resolved_coll is None or resolved_id is None:
        schema_coll, schema_id = _lookup_schema_hints(target_dir, schema_path, resolved_coll)
        resolved_coll = resolved_coll or schema_coll
        resolved_id = resolved_id or schema_id
    if resolved_coll is None:
        resolved_coll, infer_err = _infer_collection_key_from_shard(first_shard[1], first_shard[0])
        if infer_err is not None:
            return None, None, infer_err
    return resolved_coll, resolved_id, None


def _load_sharded_directory(
    target_dir: Path,
    *,
    collection_key: str | None,
    entry_id_field: str | None,
    meta_path: Path | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Load, validate, and deterministically merge all JSON shards inside ``target_dir``."""
    parsed, parse_err = _parse_directory_shards(target_dir)
    if parse_err is not None:
        return None, parse_err

    resolved_coll, resolved_id, key_err = _resolve_shard_keys(
        target_dir,
        parsed[0],
        collection_key=collection_key,
        entry_id_field=entry_id_field,
        meta_path=meta_path,
    )
    if key_err is not None or resolved_coll is None:
        return None, key_err or f"unable to determine collection key for {target_dir}"

    all_entries: list[Any] = []
    for shard_path, shard_data in parsed:
        raw_collection = shard_data.get(resolved_coll)
        if not isinstance(raw_collection, list):
            return None, f"{shard_path}: missing required collection array {resolved_coll!r}"
        all_entries.extend(raw_collection)

    id_field = resolved_id or _infer_entry_id_field(resolved_coll, all_entries)
    merged_meta: dict[str, Any] = {}
    merged_entries: list[Any] = []
    seen_ids: dict[str, str] = {}
    for shard_path, shard_data in parsed:
        meta_err = _merge_shard_metadata(merged_meta, shard_data, resolved_coll, shard_path)
        if meta_err is not None:
            return None, meta_err
        collected, dup_err = _collect_shard_entries(
            shard_data[resolved_coll],
            shard_path.name,
            id_field,
            seen_ids,
        )
        if dup_err is not None:
            return None, dup_err
        merged_entries.extend(collected)

    return {**merged_meta, resolved_coll: merged_entries}, None


_CATALOG_PAYLOAD_CACHE: dict[
    tuple[str, str, str | None, str | None, str | None],
    tuple[tuple[tuple[str, int, int], ...], str],
] = {}


def _stat_signature(
    kind: str, target: Path, meta_path: Path | None
) -> tuple[tuple[str, int, int], ...]:
    if kind == "file":
        try:
            st = os.stat(target)
        except OSError:
            return ()
        return ((target.name, st.st_mtime_ns, st.st_size),)
    try:
        with os.scandir(target) as it:
            entries = sorted(
                (e for e in it if e.name.endswith(".json") and e.is_file()), key=lambda e: e.name
            )
            sig = [(e.name, (st := e.stat()).st_mtime_ns, st.st_size) for e in entries]
    except OSError:
        return ()
    meta = meta_path if meta_path is not None else (target.parent / "meta.json")
    try:
        mst = os.stat(meta)
        sig.append(("meta.json", mst.st_mtime_ns, mst.st_size))
    except OSError:
        pass
    return tuple(sig)


def load_catalog_payload(
    catalog_path: Path,
    *,
    collection_key: str | None = None,
    entry_id_field: str | None = None,
    meta_path: Path | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Load a JSON catalog from a single ``.json`` file or a sorted domain shard directory."""
    kind, target = _resolve_catalog_target(catalog_path)
    if kind == "missing" or target is None:
        return None, f"catalog file missing: {catalog_path}"
    sig = _stat_signature(kind, target, meta_path)
    key = (
        kind,
        os.path.abspath(target),
        collection_key,
        entry_id_field,
        os.path.abspath(meta_path) if meta_path is not None else None,
    )
    if sig and (hit := _CATALOG_PAYLOAD_CACHE.get(key)) is not None and hit[0] == sig:
        return json.loads(hit[1]), None
    if kind == "file":
        payload, err = _read_single_json_object(target)
    else:
        payload, err = _load_sharded_directory(
            target,
            collection_key=collection_key,
            entry_id_field=entry_id_field,
            meta_path=meta_path,
        )
    if err is None and payload is not None and sig:
        _CATALOG_PAYLOAD_CACHE[key] = (sig, json.dumps(payload, separators=(",", ":")))
    return payload, err
