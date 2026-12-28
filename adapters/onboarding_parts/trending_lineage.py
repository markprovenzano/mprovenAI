"""Catalog/warehouse lineage parity and MMDD date-suffix normalization for trending scout."""

from __future__ import annotations

import os
import re
import sqlite3
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.model_check_parts.model_lineage import normalize_model_lineage
from adapters.onboarding_parts.provider_cache import norm_model_key
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

ANALYTICS_DB_PATH_ENV = "MPROVEN_ANALYTICS_DB_PATH"
_DEFAULT_WAREHOUSE_SQLITE = Path("ledger/analytics/eval_warehouse.sqlite")
_MMDD_TOKEN_RE = re.compile(r"^(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01])$")
_PARAM_TOKEN_RE = re.compile(r"^(?:(?:\d{1,2}x)?\d+(?:\.\d+)?[bm]|a\d+(?:\.\d+)?[bm])$", re.I)
_ACTIVE_MOE_RE = re.compile(r"-a\d+(?:\.\d+)?[bm]$", re.I)
_SLOT_PREFIX_RE = re.compile(r"^(?:mod|local_gpu|local_cpu|local|cloud)[-_]+", re.I)
_COMPACT_STRIP_RE = re.compile(r"[^a-z0-9]+")


def normalize_trending_lineage(raw_id: str | None) -> str:
    """Normalize a model ID into canonical lineage while stripping trailing 4-digit MMDD tags."""
    lineage = normalize_model_lineage(raw_id)
    if not lineage:
        return ""
    parts = lineage.split("-")
    while len(parts) > 1 and _MMDD_TOKEN_RE.fullmatch(parts[-1]):
        parts.pop()
    return "-".join(parts)


def compact_lineage_key(lineage: str) -> str:
    """Collapse separators so ``15`` and ``1.5`` slot tokens match cleanly."""
    return _COMPACT_STRIP_RE.sub("", lineage.lower())


def extract_param_size_tokens(text: str) -> list[str]:
    """Extract lowercase parameter-size tokens (such as ``30b``, ``8b``, ``a3b``) from an ID."""
    tokens = [tok for tok in re.split(r"[:/\-_\s]+", text.strip().lower()) if tok]
    return [tok for tok in tokens if _PARAM_TOKEN_RE.fullmatch(tok)]


def strip_param_size_suffix(lineage: str) -> str:
    """Remove trailing parameter-size tokens from a normalized lineage when a base remains."""
    parts = [p for p in lineage.split("-") if p]
    while len(parts) > 1 and _PARAM_TOKEN_RE.fullmatch(parts[-1]):
        parts.pop()
    return "-".join(parts)


def strip_active_moe_suffix(lineage: str) -> str:
    """Strip a trailing MoE active-parameter tag (such as ``-a3b``) from a lineage."""
    return _ACTIVE_MOE_RE.sub("", lineage)


def record_indexed_model_ref(
    raw_value: Any,
    lineages: set[str],
    raw_keys: set[str],
    *,
    slot_id: Any = None,
) -> None:
    """Index upstream model, explicit lineage, and ``slot_id`` parameter-size parity tokens."""
    text = str(raw_value or "").strip()
    slot_text = str(slot_id or "").strip()
    up_params = extract_param_size_tokens(text) if text else []
    slot_params = extract_param_size_tokens(slot_text) if slot_text else []

    lin = ""
    if text:
        raw_keys.add(norm_model_key(text))
        lin = normalize_trending_lineage(text)
        if lin:
            lineages.add(lin)
            raw_keys.add(f"compact:{compact_lineage_key(lin)}")
            moe_base = strip_active_moe_suffix(lin)
            if moe_base and moe_base != lin:
                lineages.add(moe_base)
                raw_keys.add(f"compact:{compact_lineage_key(moe_base)}")

    if slot_text:
        slot_body = _SLOT_PREFIX_RE.sub("", slot_text).strip("-_")
        if slot_body and (slot_lin := normalize_trending_lineage(slot_body)):
            lineages.add(slot_lin)
            raw_keys.add(f"compact:{compact_lineage_key(slot_lin)}")
        if lin and not up_params and slot_params:
            combined = f"{lin}-{'-'.join(slot_params)}"
            lineages.add(combined)
            raw_keys.add(f"compact:{compact_lineage_key(combined)}")

    if lin and not up_params and not slot_params:
        raw_keys.add(f"sizeless:{lin}")


def matches_indexed_lineage(
    lineage: str,
    raw_keys: set[str],
    indexed: tuple[set[str], set[str]],
) -> bool:
    """Return True when a trending candidate matches an indexed catalog or warehouse entry."""
    idx_lineages, idx_keys = indexed
    if lineage in idx_lineages or bool(raw_keys & idx_keys):
        return True
    if f"compact:{compact_lineage_key(lineage)}" in idx_keys:
        return True
    moe_base = strip_active_moe_suffix(lineage)
    if moe_base and (
        moe_base in idx_lineages or f"compact:{compact_lineage_key(moe_base)}" in idx_keys
    ):
        return True
    sizeless = strip_param_size_suffix(lineage)
    return bool(sizeless and f"sizeless:{sizeless}" in idx_keys)


def _load_optional_catalog(supplied: Mapping[str, Any] | None, path: Path) -> Mapping[str, Any]:
    if supplied is not None:
        return supplied
    loaded, err = load_catalog_payload(path)
    return loaded if err is None and isinstance(loaded, Mapping) else {}


def load_catalog_lineage_index(
    workspace_root: Path,
    *,
    models_catalog: Mapping[str, Any] | None = None,
    onboarding_profiles: Mapping[str, Any] | None = None,
) -> tuple[set[str], set[str]]:
    """Collect normalized canonical lineages, slot tokens, and keys read-only from catalogs."""
    models_doc = _load_optional_catalog(models_catalog, workspace_root / "catalogs" / "models.json")
    profiles_doc = _load_optional_catalog(
        onboarding_profiles, workspace_root / "catalogs" / "onboarding_profiles.json"
    )
    lineages: set[str] = set()
    raw_keys: set[str] = set()
    for entry in models_doc.get("models") or ():
        if isinstance(entry, Mapping):
            sid = entry.get("model_id")
            record_indexed_model_ref(entry.get("upstream_model"), lineages, raw_keys, slot_id=sid)
            record_indexed_model_ref(entry.get("model_lineage"), lineages, raw_keys, slot_id=sid)
    for prof in profiles_doc.get("profiles") or ():
        if isinstance(prof, Mapping) and str(prof.get("entity_catalog") or "") == "models.json":
            record_indexed_model_ref(
                prof.get("default_upstream_model"),
                lineages,
                raw_keys,
                slot_id=prof.get("entity_id"),
            )
    return lineages, raw_keys


def resolve_scout_warehouse_path(
    workspace_root: Path, analytics_db_path: Path | str | None = None
) -> Path | None:
    """Resolve an existing ``eval_warehouse.sqlite`` path isolated from live ledger in tests."""
    raw = analytics_db_path or os.environ.get(ANALYTICS_DB_PATH_ENV, "").strip() or None
    if raw is not None:
        return Path(raw) if Path(raw).is_file() else None
    if "unittest" in sys.modules:
        return None
    default_path = workspace_root / _DEFAULT_WAREHOUSE_SQLITE
    return default_path if default_path.is_file() else None


def load_warehouse_evaluated_index(
    workspace_root: Path, *, analytics_db_path: Path | str | None = None
) -> tuple[set[str], set[str], bool]:
    """Read evaluated model lineages, slot IDs, and upstream IDs strictly read-only."""
    db_path = resolve_scout_warehouse_path(workspace_root, analytics_db_path)
    if db_path is None:
        return set(), set(), False
    try:
        conn = sqlite3.connect(f"file:{db_path.resolve().as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        return set(), set(), False
    rows: list[tuple[Any, ...]] = []
    try:
        for query in (
            "SELECT slot_id, upstream_model, canonical_lineage FROM v_model_behavior_dossier",
            "SELECT NULL, upstream_model, canonical_lineage FROM v_model_behavior_dossier",
            "SELECT slot_id, upstream_model, NULL FROM dim_models",
        ):
            try:
                rows = list(conn.execute(query).fetchall())
                break
            except sqlite3.Error:
                continue
    finally:
        conn.close()
    lineages: set[str] = set()
    raw_keys: set[str] = set()
    for slot_id, upstream, explicit_lin in rows:
        record_indexed_model_ref(upstream, lineages, raw_keys, slot_id=slot_id)
        if explicit_lin:
            record_indexed_model_ref(explicit_lin, lineages, raw_keys, slot_id=slot_id)
    return lineages, raw_keys, True


__all__ = [
    "ANALYTICS_DB_PATH_ENV",
    "compact_lineage_key",
    "extract_param_size_tokens",
    "load_catalog_lineage_index",
    "load_warehouse_evaluated_index",
    "matches_indexed_lineage",
    "normalize_trending_lineage",
    "record_indexed_model_ref",
    "resolve_scout_warehouse_path",
    "strip_active_moe_suffix",
    "strip_param_size_suffix",
]
