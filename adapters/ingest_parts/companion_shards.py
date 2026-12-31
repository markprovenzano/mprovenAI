"""Domain-shard routing and compact atomic JSON writers for model companion catalogs."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

MODEL_CAPABILITIES_CATALOG = "model_capabilities.json"
ONBOARDING_PROFILES_CATALOG = "onboarding_profiles.json"
_DEFAULT_SHARD_LINES = 500
_DEFAULT_SHARD_ENTRIES = 40
_ENTRY_LINE_RESERVE = 24
_INLINE_LIST_WIDTH = 140
_INLINE_DICT_WIDTH = 108
_NESTED_DICT_INDENT = 4


def _is_scalar_json(item: Any) -> bool:
    """Return True for JSON primitive values."""
    return isinstance(item, str | int | float | bool) or item is None


def _dump_compact_list(items: list[Any], indent: int) -> str:
    """Serialize a JSON list inline when short and scalar-only, else multi-line."""
    if not items:
        return "[]"
    if all(_is_scalar_json(item) for item in items):
        inline = "[" + ", ".join(json.dumps(item, ensure_ascii=False) for item in items) + "]"
        if len(inline) <= _INLINE_LIST_WIDTH:
            return inline
    pad, inner = " " * indent, " " * (indent + 2)
    rendered = [f"{inner}{dump_compact_json(item, indent + 2)}" for item in items]
    return "[\n" + ",\n".join(rendered) + f"\n{pad}]"


def dump_compact_json(value: Any, indent: int = 0) -> str:
    """Serialize JSON with 2-space indent while keeping short scalar lists compact."""
    if isinstance(value, list):
        return _dump_compact_list(value, indent)
    if isinstance(value, dict):
        if not value:
            return "{}"
        if indent >= _NESTED_DICT_INDENT and all(_is_scalar_json(v) for v in value.values()):
            pairs = [
                f"{json.dumps(str(k), ensure_ascii=False)}: {json.dumps(v, ensure_ascii=False)}"
                for k, v in value.items()
            ]
            inline = "{" + ", ".join(pairs) + "}"
            if len(inline) <= _INLINE_DICT_WIDTH:
                return inline
        pad, inner = " " * indent, " " * (indent + 2)
        entries = [
            f"{inner}{json.dumps(str(k), ensure_ascii=False)}: {dump_compact_json(v, indent + 2)}"
            for k, v in value.items()
        ]
        return "{\n" + ",\n".join(entries) + f"\n{pad}" + "}"
    return json.dumps(value, ensure_ascii=False)


def atomic_write_compact_json(target_path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write compact-formatted UTF-8 JSON to ``target_path``."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = dump_compact_json(dict(payload)) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".ingest_", suffix=".tmp", dir=str(target_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized)
        os.replace(tmp_path, target_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _positive_cap(value: Any, default: int) -> int:
    return (
        int(value)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0
        else default
    )


def read_catalog_curation_caps(
    workspace_root: Path,
    catalog_file: str,
    *,
    default_lines: int = _DEFAULT_SHARD_LINES,
    default_entries: int = _DEFAULT_SHARD_ENTRIES,
) -> tuple[int, int]:
    """Read ``(max_recommended_lines, max_recommended_entries)`` from ``catalogs/meta.json``."""
    meta_path = workspace_root / "catalogs" / "meta.json"
    if not meta_path.is_file():
        return default_lines, default_entries
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default_lines, default_entries
    for entry in meta.get("catalog_registry") or ():
        if isinstance(entry, Mapping) and entry.get("catalog_file") == catalog_file:
            cur = entry.get("curation_policy")
            if isinstance(cur, Mapping):
                return (
                    _positive_cap(cur.get("max_recommended_lines"), default_lines),
                    _positive_cap(cur.get("max_recommended_entries"), default_entries),
                )
    return default_lines, default_entries


def count_shard_entries(path: Path, collection_key: str) -> int:
    """Return the current number of entries in ``collection_key`` for one JSON shard file."""
    if not path.is_file():
        return 0
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    raw = parsed.get(collection_key) if isinstance(parsed, Mapping) else None
    return len(raw) if isinstance(raw, list) else 0


def exact_post_append_size(
    candidate: Path,
    collection_key: str,
    record: Mapping[str, Any],
    *,
    staged_docs: Mapping[Path, Mapping[str, Any]] | None = None,
) -> tuple[int, int]:
    """Return exact ``(line_count, entry_count)`` after appending ``record`` to ``candidate``."""
    in_staged = staged_docs is not None and candidate in staged_docs
    disk_lines = 0
    if in_staged and staged_docs is not None:
        base_doc = dict(staged_docs[candidate])
    elif candidate.is_file():
        try:
            raw_text = candidate.read_text(encoding="utf-8")
            disk_lines = len(raw_text.splitlines())
            parsed = json.loads(raw_text)
            base_doc = dict(parsed) if isinstance(parsed, Mapping) else {collection_key: []}
        except (OSError, json.JSONDecodeError):
            base_doc = {collection_key: []}
    else:
        base_doc = {collection_key: []}
    base_rendered = len(dump_compact_json(base_doc).splitlines()) if disk_lines else 0
    updated_entries = [*list(base_doc.get(collection_key) or ()), dict(record)]
    after_rendered = len(
        dump_compact_json({**base_doc, collection_key: updated_entries}).splitlines()
    )
    effective_lines = (
        after_rendered
        if in_staged or not disk_lines
        else max(disk_lines + (after_rendered - base_rendered), after_rendered)
    )
    return effective_lines, len(updated_entries)


def _has_shard_headroom(  # noqa: PLR0913
    path: Path,
    *,
    max_lines: int,
    max_entries: int,
    collection_key: str,
    projected_extra_lines: int = 0,
    projected_extra_entries: int = 0,
) -> bool:
    """Return True when ``path`` can accept a new entry inside line and entry caps."""
    current_lines = len(path.read_text(encoding="utf-8").splitlines()) if path.is_file() else 0
    if (current_lines + projected_extra_lines + _ENTRY_LINE_RESERVE) > max_lines:
        return False
    current_entries = count_shard_entries(path, collection_key)
    return (current_entries + projected_extra_entries + 1) <= max_entries


def _pick_shard_with_headroom(  # noqa: PLR0913
    shard_dir: Path,
    naming: tuple[str, str, int],
    *,
    caps: tuple[int, int],
    collection_key: str,
    record: Mapping[str, Any] | None = None,
    staged_docs: Mapping[Path, Mapping[str, Any]] | None = None,
    projected_extra_lines: int = 0,
    projected_extra_entries: int = 0,
    projected_lines_by_path: Mapping[Path, int] | None = None,
    projected_entries_by_path: Mapping[Path, int] | None = None,
) -> Path:
    """Select the preferred domain shard when within line and entry headroom, else overflow."""
    max_lines, max_entries = caps
    preferred_name, overflow_suffix, overflow_start = naming
    use_exact = record is not None and (
        staged_docs is not None
        or (
            projected_lines_by_path is None
            and projected_entries_by_path is None
            and projected_extra_lines == 0
            and projected_extra_entries == 0
        )
    )

    def _fits(candidate: Path) -> bool:
        if use_exact and record is not None:
            lines_after, entries_after = exact_post_append_size(
                candidate, collection_key, record, staged_docs=staged_docs
            )
            return lines_after <= max_lines and entries_after <= max_entries
        extra_l = projected_extra_lines + (
            projected_lines_by_path.get(candidate, 0) if projected_lines_by_path else 0
        )
        extra_e = projected_extra_entries + (
            projected_entries_by_path.get(candidate, 0) if projected_entries_by_path else 0
        )
        if not candidate.is_file() and extra_l == 0 and extra_e == 0:
            return True
        return _has_shard_headroom(
            candidate,
            max_lines=max_lines,
            max_entries=max_entries,
            collection_key=collection_key,
            projected_extra_lines=extra_l,
            projected_extra_entries=extra_e,
        )

    preferred = shard_dir / preferred_name
    if _fits(preferred):
        return preferred
    for idx in range(overflow_start, 99):
        candidate = shard_dir / f"{idx:02d}_{overflow_suffix}.json"
        if _fits(candidate):
            return candidate
    return shard_dir / f"98_{overflow_suffix}.json"


def select_capability_shard(  # noqa: PLR0913
    workspace_root: Path,
    record: Mapping[str, Any],
    *,
    staged_docs: Mapping[Path, Mapping[str, Any]] | None = None,
    projected_extra_lines: int = 0,
    projected_extra_entries: int = 0,
    projected_lines_by_path: Mapping[Path, int] | None = None,
    projected_entries_by_path: Mapping[Path, int] | None = None,
) -> Path:
    """Choose the local or cloud ``catalogs/model_capabilities/`` shard with headroom."""
    cap_dir = workspace_root / "catalogs" / "model_capabilities"
    if not cap_dir.is_dir():
        return workspace_root / "catalogs" / MODEL_CAPABILITIES_CATALOG
    caps = read_catalog_curation_caps(
        workspace_root, MODEL_CAPABILITIES_CATALOG, default_entries=40
    )
    is_local = str(record.get("runtime_class") or "").strip().lower().startswith("local_")
    preferred = "01_local_capabilities.json" if is_local else "02_cloud_capabilities.json"
    suffix = "local_capabilities" if is_local else "cloud_capabilities"
    return _pick_shard_with_headroom(
        cap_dir,
        (preferred, suffix, 3),
        caps=caps,
        collection_key="model_capabilities",
        record=record,
        staged_docs=staged_docs,
        projected_extra_lines=projected_extra_lines,
        projected_extra_entries=projected_extra_entries,
        projected_lines_by_path=projected_lines_by_path,
        projected_entries_by_path=projected_entries_by_path,
    )


def select_onboarding_profile_shard(  # noqa: PLR0913
    workspace_root: Path,
    record: Mapping[str, Any],
    *,
    staged_docs: Mapping[Path, Mapping[str, Any]] | None = None,
    projected_extra_lines: int = 0,
    projected_extra_entries: int = 0,
    projected_lines_by_path: Mapping[Path, int] | None = None,
    projected_entries_by_path: Mapping[Path, int] | None = None,
) -> Path:
    """Choose the domain ``catalogs/onboarding_profiles/`` shard without touching policy shards."""
    prof_dir = workspace_root / "catalogs" / "onboarding_profiles"
    if not prof_dir.is_dir():
        return workspace_root / "catalogs" / ONBOARDING_PROFILES_CATALOG
    caps = read_catalog_curation_caps(
        workspace_root, ONBOARDING_PROFILES_CATALOG, default_entries=50
    )
    is_secret = (
        str(record.get("entity_kind") or "").strip() == "secret_adapter"
        or str(record.get("entity_catalog") or "").strip() == "secrets.json"
    )
    if is_secret:
        preferred, suffix = "02_secret_profiles.json", "secret_profiles"
    elif str(record.get("deployment_mode") or "").strip() == "local_endpoint":
        preferred, suffix = "03_local_model_profiles.json", "local_model_profiles"
    else:
        preferred, suffix = "04_cloud_model_profiles.json", "cloud_model_profiles"
    return _pick_shard_with_headroom(
        prof_dir,
        (preferred, suffix, 5),
        caps=caps,
        collection_key="profiles",
        record=record,
        staged_docs=staged_docs,
        projected_extra_lines=projected_extra_lines,
        projected_extra_entries=projected_extra_entries,
        projected_lines_by_path=projected_lines_by_path,
        projected_entries_by_path=projected_entries_by_path,
    )


__all__ = [
    "MODEL_CAPABILITIES_CATALOG",
    "ONBOARDING_PROFILES_CATALOG",
    "atomic_write_compact_json",
    "count_shard_entries",
    "dump_compact_json",
    "exact_post_append_size",
    "read_catalog_curation_caps",
    "select_capability_shard",
    "select_onboarding_profile_shard",
]
