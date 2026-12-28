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


def _catalog_max_shard_lines(workspace_root: Path, catalog_file: str) -> int:
    """Read ``max_recommended_lines`` for ``catalog_file`` from ``catalogs/meta.json``."""
    meta_path = workspace_root / "catalogs" / "meta.json"
    if not meta_path.is_file():
        return _DEFAULT_SHARD_LINES
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _DEFAULT_SHARD_LINES
    for entry in meta.get("catalog_registry") or ():
        if isinstance(entry, Mapping) and entry.get("catalog_file") == catalog_file:
            cur = entry.get("curation_policy")
            if isinstance(cur, Mapping) and isinstance(cur.get("max_recommended_lines"), int):
                return int(cur["max_recommended_lines"])
    return _DEFAULT_SHARD_LINES


def _has_shard_headroom(path: Path, *, max_lines: int, projected_extra_lines: int = 0) -> bool:
    """Return True when ``path`` can accept a new entry inside ``max_lines``."""
    current = len(path.read_text(encoding="utf-8").splitlines()) if path.is_file() else 0
    return (current + projected_extra_lines + _ENTRY_LINE_RESERVE) <= max_lines


def _pick_shard_with_headroom(
    shard_dir: Path,
    naming: tuple[str, str, int],
    *,
    max_lines: int,
    projected_extra_lines: int = 0,
) -> Path:
    """Select the preferred domain shard when within headroom, else a numbered overflow shard."""
    preferred_name, overflow_suffix, overflow_start = naming
    preferred = shard_dir / preferred_name
    if not preferred.is_file() or _has_shard_headroom(
        preferred, max_lines=max_lines, projected_extra_lines=projected_extra_lines
    ):
        return preferred
    for idx in range(overflow_start, 99):
        candidate = shard_dir / f"{idx:02d}_{overflow_suffix}.json"
        if not candidate.is_file() or _has_shard_headroom(
            candidate, max_lines=max_lines, projected_extra_lines=projected_extra_lines
        ):
            return candidate
    return shard_dir / f"98_{overflow_suffix}.json"


def select_capability_shard(
    workspace_root: Path,
    record: Mapping[str, Any],
    *,
    projected_extra_lines: int = 0,
) -> Path:
    """Choose the local or cloud ``catalogs/model_capabilities/`` shard with headroom."""
    cap_dir = workspace_root / "catalogs" / "model_capabilities"
    if not cap_dir.is_dir():
        return workspace_root / "catalogs" / MODEL_CAPABILITIES_CATALOG
    max_lines = _catalog_max_shard_lines(workspace_root, MODEL_CAPABILITIES_CATALOG)
    is_local = str(record.get("runtime_class") or "").strip().lower().startswith("local_")
    preferred = "01_local_capabilities.json" if is_local else "02_cloud_capabilities.json"
    suffix = "local_capabilities" if is_local else "cloud_capabilities"
    return _pick_shard_with_headroom(
        cap_dir,
        (preferred, suffix, 3),
        max_lines=max_lines,
        projected_extra_lines=projected_extra_lines,
    )


def select_onboarding_profile_shard(
    workspace_root: Path,
    record: Mapping[str, Any],
    *,
    projected_extra_lines: int = 0,
) -> Path:
    """Choose the domain ``catalogs/onboarding_profiles/`` shard without touching policy shards."""
    prof_dir = workspace_root / "catalogs" / "onboarding_profiles"
    if not prof_dir.is_dir():
        return workspace_root / "catalogs" / ONBOARDING_PROFILES_CATALOG
    max_lines = _catalog_max_shard_lines(workspace_root, ONBOARDING_PROFILES_CATALOG)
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
        max_lines=max_lines,
        projected_extra_lines=projected_extra_lines,
    )


__all__ = [
    "MODEL_CAPABILITIES_CATALOG",
    "ONBOARDING_PROFILES_CATALOG",
    "atomic_write_compact_json",
    "dump_compact_json",
    "select_capability_shard",
    "select_onboarding_profile_shard",
]
