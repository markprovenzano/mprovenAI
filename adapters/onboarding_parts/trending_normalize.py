"""Lineage deduplication, VRAM estimation, modality, catalog, and warehouse cross-checks."""

from __future__ import annotations

import math
import os
import re
import sqlite3
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.eval_parts.modality import classify_model_modality
from adapters.model_check_parts.model_lineage import normalize_model_lineage
from adapters.onboarding_parts.provider_cache import norm_model_key
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

ANALYTICS_DB_PATH_ENV = "MPROVEN_ANALYTICS_DB_PATH"
_DEFAULT_WAREHOUSE_SQLITE = Path("ledger/analytics/eval_warehouse.sqlite")
_MOE_PARAMS_RE = re.compile(r"(?<![a-z0-9])(\d{1,2})\s*x\s*(\d+(?:\.\d+)?)\s*b(?![a-z0-9])", re.I)
_BILLIONS_RE = re.compile(r"(?<![a-z0-9])(\d+(?:\.\d+)?)\s*b(?![a-z0-9])", re.I)
_MILLIONS_RE = re.compile(r"(?<![a-z0-9])(\d+(?:\.\d+)?)\s*m(?![a-z0-9])", re.I)
_MIN_PARAMS_B, _MAX_PARAMS_B = 0.05, 2000.0
_MIN_PARAMS_M, _MAX_PARAMS_M = 50.0, 999.0
_Q4_BYTES_WITH_OVERHEAD, _Q4_BASE_VRAM_OVERHEAD_GB = 0.6, 1.0


def _parse_params_from_text(text: str) -> float | None:
    if not text:
        return None
    if (moe := _MOE_PARAMS_RE.search(text)) and (
        _MIN_PARAMS_B <= (tot := float(moe.group(1)) * float(moe.group(2))) <= _MAX_PARAMS_B
    ):
        return round(tot, 2)
    if (mb := _BILLIONS_RE.search(text)) and _MIN_PARAMS_B <= (
        val := float(mb.group(1))
    ) <= _MAX_PARAMS_B:
        return round(val, 2)
    if (mm := _MILLIONS_RE.search(text)) and _MIN_PARAMS_M <= (
        vm := float(mm.group(1))
    ) <= _MAX_PARAMS_M:
        return round(vm / 1000.0, 2)
    return None


def estimate_params_b(
    model_id: str,
    *,
    display_name: str = "",
    tags: Sequence[str] = (),
    metadata: Mapping[str, Any] | None = None,
) -> float | None:
    """Estimate parameter count in billions from metadata, model ID, display name, or tags."""
    if isinstance(metadata, Mapping):
        st_total = metadata.get("safetensors_total")
        if isinstance(st_total, int | float) and not isinstance(st_total, bool) and st_total > 0:
            est = round(float(st_total) / 1e9, 2)
            if _MIN_PARAMS_B <= est <= _MAX_PARAMS_B:
                return est
        param_str = str(metadata.get("parameter_size") or "").strip()
        if param_str and (parsed := _parse_params_from_text(param_str)):
            return parsed
    for text in (model_id, display_name, " ".join(str(t) for t in tags)):
        if parsed := _parse_params_from_text(text):
            return parsed
    return None


def estimate_vram_gb_q4(params_b: float | None) -> float | None:
    """Estimate 4-bit quantization (Q4 + KV-cache) VRAM footprint in GB."""
    if params_b is None or params_b <= 0:
        return None
    return round(params_b * _Q4_BYTES_WITH_OVERHEAD + _Q4_BASE_VRAM_OVERHEAD_GB, 2)


def _record_catalog_ref(raw_value: Any, lineages: set[str], raw_keys: set[str]) -> None:
    text = str(raw_value or "").strip()
    if not text:
        return
    raw_keys.add(norm_model_key(text))
    if lin := normalize_model_lineage(text):
        lineages.add(lin)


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
    """Collect normalized canonical lineages and upstream keys read-only from catalogs/models/."""
    models_doc = _load_optional_catalog(models_catalog, workspace_root / "catalogs" / "models.json")
    profiles_doc = _load_optional_catalog(
        onboarding_profiles, workspace_root / "catalogs" / "onboarding_profiles.json"
    )
    lineages: set[str] = set()
    raw_keys: set[str] = set()
    for entry in models_doc.get("models") or ():
        if isinstance(entry, Mapping):
            _record_catalog_ref(entry.get("upstream_model"), lineages, raw_keys)
            _record_catalog_ref(entry.get("model_lineage"), lineages, raw_keys)
    for prof in profiles_doc.get("profiles") or ():
        if isinstance(prof, Mapping) and str(prof.get("entity_catalog") or "") == "models.json":
            _record_catalog_ref(prof.get("default_upstream_model"), lineages, raw_keys)
    return lineages, raw_keys


def resolve_scout_warehouse_path(
    workspace_root: Path, analytics_db_path: Path | str | None = None
) -> Path | None:
    """Resolve an existing eval_warehouse.sqlite path isolated from live ledger in unit tests."""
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
    """Read evaluated model lineages and upstream IDs strictly read-only from eval_warehouse."""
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
            "SELECT upstream_model, canonical_lineage FROM v_model_behavior_dossier",
            "SELECT upstream_model, NULL FROM dim_models",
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
    for upstream, explicit_lin in rows:
        _record_catalog_ref(upstream, lineages, raw_keys)
        if lin_str := str(explicit_lin or "").strip().lower():
            lineages.add(lin_str)
    return lineages, raw_keys, True


def _raw_popularity_weight(source: str, metrics: Mapping[str, Any], rank: int, total: int) -> float:
    if source == "huggingface":
        trend = float(metrics.get("trending_score") or 0.0)
        if trend > 0:
            return math.log1p(trend)
        return math.log1p(float(metrics.get("downloads") or 0)) + math.log1p(
            float(metrics.get("likes") or 0)
        )
    if source == "ollama" and (pulls := float(metrics.get("pulls") or 0)) > 0:
        return math.log1p(pulls)
    return float(max(1, total - rank + 1))


def _compute_source_relative_scores(raw_items: Sequence[Mapping[str, Any]]) -> list[float]:
    counts: dict[str, int] = {}
    for item in raw_items:
        src = str(item.get("source") or "unknown")
        counts[src] = counts.get(src, 0) + 1
    by_source: dict[str, list[tuple[int, float]]] = {}
    for idx, item in enumerate(raw_items):
        src = str(item.get("source") or "unknown")
        raw_metrics = item.get("metrics")
        metrics: Mapping[str, Any] = raw_metrics if isinstance(raw_metrics, Mapping) else {}
        rank = int(item.get("source_rank") or (idx + 1))
        by_source.setdefault(src, []).append(
            (idx, _raw_popularity_weight(src, metrics, rank, counts[src]))
        )
    scores = [0.0] * len(raw_items)
    for entries in by_source.values():
        max_w = max((w for _, w in entries), default=0.0)
        for idx, weight in entries:
            scores[idx] = round(weight / max_w, 4) if max_w > 0 else 0.0
    return scores


def _merge_item_into_bucket(
    bucket: dict[str, Any],
    item: Mapping[str, Any],
    *,
    rel_score: float,
    modality: str,
    params_b: float | None,
) -> None:
    source = str(item.get("source") or "unknown")
    if source not in bucket["sources"]:
        bucket["sources"].append(source)
    for ref in item.get("refs") or ():
        if (ref_str := str(ref).strip()) and ref_str not in bucket["model_urls_or_refs"]:
            bucket["model_urls_or_refs"].append(ref_str)
    if raw_id := str(item.get("model_id") or "").strip():
        bucket["_raw_keys"].add(norm_model_key(raw_id))
    if params_b is not None and bucket["estimated_params_b"] is None:
        bucket["estimated_params_b"] = params_b
    if modality != "chat" and bucket["modality"] == "chat":
        bucket["modality"] = modality
    raw_metrics = item.get("metrics")
    src_metrics = dict(raw_metrics) if isinstance(raw_metrics, Mapping) else {}
    prior = bucket["_by_source"].get(source)
    if prior is None or rel_score > float(prior.get("relative_score") or 0.0):
        bucket["_by_source"][source] = {**src_metrics, "relative_score": rel_score}


def _build_merged_candidates(
    raw_items: Sequence[Mapping[str, Any]], *, catalogs_dir: Path | None
) -> list[dict[str, Any]]:
    rel_scores = _compute_source_relative_scores(raw_items)
    merged: dict[str, dict[str, Any]] = {}
    for item, rel_score in zip(raw_items, rel_scores, strict=True):
        if not (raw_id := str(item.get("model_id") or "").strip()):
            continue
        lineage = normalize_model_lineage(raw_id) or norm_model_key(raw_id)
        display_name = str(item.get("display_name") or raw_id).strip()
        meta = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else None
        raw_tags = item.get("tags")
        tags: Sequence[str] = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else ()
        modality = classify_model_modality(
            raw_id, str(item.get("source") or ""), model_metadata=meta, catalogs_dir=catalogs_dir
        )
        params_b = estimate_params_b(raw_id, display_name=display_name, tags=tags, metadata=meta)
        bucket = merged.setdefault(
            lineage,
            {
                "canonical_id": lineage,
                "canonical_lineage": lineage,
                "display_name": display_name,
                "sources": [],
                "model_urls_or_refs": [],
                "estimated_params_b": params_b,
                "modality": modality,
                "_raw_keys": set(),
                "_by_source": {},
            },
        )
        _merge_item_into_bucket(
            bucket, item, rel_score=rel_score, modality=modality, params_b=params_b
        )
    return list(merged.values())


def _build_candidate_record(
    bucket: dict[str, Any],
    vram_gb: float,
    catalog_index: tuple[set[str], set[str]],
    warehouse_index: tuple[set[str], set[str]],
) -> tuple[dict[str, Any], float | None]:
    cat_lineages, cat_keys = catalog_index
    wh_lineages, wh_keys = warehouse_index
    lineage = str(bucket["canonical_lineage"])
    raw_keys, by_source = bucket.pop("_raw_keys"), bucket.pop("_by_source")
    vram_est = estimate_vram_gb_q4(bucket["estimated_params_b"])
    score = round(sum(float(m.get("relative_score") or 0.0) for m in by_source.values()), 4)
    record = {
        "canonical_id": bucket["canonical_id"],
        "canonical_lineage": lineage,
        "display_name": bucket["display_name"],
        "sources": sorted(bucket["sources"]),
        "model_urls_or_refs": list(bucket["model_urls_or_refs"]),
        "estimated_params_b": bucket["estimated_params_b"],
        "estimated_vram_gb": vram_est,
        "vram_fit_local": bool(vram_est is not None and vram_est <= float(vram_gb)),
        "modality": bucket["modality"],
        "already_in_catalog": lineage in cat_lineages or bool(raw_keys & cat_keys),
        "already_evaluated_in_warehouse": lineage in wh_lineages or bool(raw_keys & wh_keys),
        "popularity_signal": {
            "score": score,
            "source_count": len(by_source),
            "by_source": dict(sorted(by_source.items())),
        },
    }
    return record, vram_est


def normalize_and_deduplicate_candidates(  # noqa: PLR0913
    raw_items: Sequence[Mapping[str, Any]],
    *,
    vram_gb: float,
    catalog_index: tuple[set[str], set[str]],
    warehouse_index: tuple[set[str], set[str]],
    catalogs_dir: Path | None = None,
    include_cataloged: bool = False,
    include_non_chat: bool = False,
    limit: int = 15,
) -> dict[str, Any]:
    """Deduplicate, enrich, filter, and dynamically rank trending model candidates."""
    excluded = {"non_chat_modality": 0, "over_vram": 0, "already_in_catalog": 0}
    non_chat_by_mod: dict[str, int] = {}
    accepted: list[dict[str, Any]] = []
    for bucket in _build_merged_candidates(raw_items, catalogs_dir=catalogs_dir):
        candidate, vram_est = _build_candidate_record(
            bucket, vram_gb, catalog_index, warehouse_index
        )
        if candidate["modality"] != "chat":
            mod = str(candidate["modality"])
            non_chat_by_mod[mod] = non_chat_by_mod.get(mod, 0) + 1
            if not include_non_chat:
                excluded["non_chat_modality"] += 1
                continue
        if vram_est is not None and vram_est > float(vram_gb):
            excluded["over_vram"] += 1
            continue
        if candidate["already_in_catalog"] and not include_cataloged:
            excluded["already_in_catalog"] += 1
            continue
        accepted.append(candidate)
    accepted.sort(
        key=lambda r: (
            -float(r["popularity_signal"]["score"]),
            -len(r["sources"]),
            r["canonical_id"],
        )
    )
    return {
        "candidates": accepted[: max(1, int(limit))],
        "total_candidates_matched": len(accepted),
        "excluded_counts": excluded,
        "excluded_non_chat_by_modality": dict(sorted(non_chat_by_mod.items())),
    }


__all__ = [
    "ANALYTICS_DB_PATH_ENV",
    "estimate_params_b",
    "estimate_vram_gb_q4",
    "load_catalog_lineage_index",
    "load_warehouse_evaluated_index",
    "normalize_and_deduplicate_candidates",
    "resolve_scout_warehouse_path",
]
