"""Read-only warehouse, reward-calibration, feedback, and discovery signals."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.contract_parts.lineage import match_local_model_tag
from adapters.quota_parts.compute_cloud_calibration import (
    ANALYTICS_DB_PATH_ENV,
    DEFAULT_REWARD_CALIBRATION_PATH,
    REWARD_CALIBRATION_PATH_ENV,
    canonicalize_signal_map,
    load_calibrated_slot_weights,
    load_json_mapping,
    lookup_calibrated_signal,
    merge_single_slot_signal,
    opt_float,
    opt_pos_float,
    resolve_readonly_telemetry_path,
    resolve_slot_alias_map,
    sample_count,
)

DEFAULT_FEEDBACK_PATH = Path("ledger/routing_feedback.json")
DEFAULT_WAREHOUSE_PATH = Path("ledger/analytics/eval_warehouse.sqlite")
DEFAULT_PROVIDER_MODELS_CACHE_PATH = Path("ledger/provider_models_cache.json")
DEFAULT_PROVIDER_CACHE_TTL_SECONDS = 86_400


def load_provider_models_cache(path: Path | None) -> dict[str, Any]:
    """Read an existing redacted provider discovery cache, returning a clean empty envelope."""
    empty: dict[str, Any] = {
        "version": 1,
        "ttl_seconds": DEFAULT_PROVIDER_CACHE_TTL_SECONDS,
        "providers": {},
    }
    if path is None or not path.is_file():
        return empty
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty
    if not isinstance(parsed, Mapping):
        return empty
    providers = parsed.get("providers")
    return {
        "version": 1,
        "ttl_seconds": int(parsed.get("ttl_seconds") or DEFAULT_PROVIDER_CACHE_TTL_SECONDS),
        "providers": dict(providers) if isinstance(providers, Mapping) else {},
    }


def _merge_usage_rows(
    merged: dict[str, dict[str, Any]], raw_models: Any, aliases: Mapping[str, str]
) -> None:
    if not isinstance(raw_models, Sequence) or isinstance(raw_models, str | bytes):
        return
    for entry in raw_models:
        raw_mid = str(entry.get("model_id") or "").strip() if isinstance(entry, Mapping) else ""
        if mid := aliases.get(raw_mid, raw_mid):
            cur = merged.setdefault(mid, {})
            cur.update({k: v for k, v in entry.items() if k not in cur or k == "requests"})


def index_feedback_slots(
    feedback: Mapping[str, Any] | None,
    *,
    models: Sequence[Mapping[str, Any]] | None = None,
    alias_map: Mapping[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Merge slot outcomes with observed usage rows, resolving legacy slot aliases."""
    if not isinstance(feedback, Mapping):
        return {}
    by_id = (
        {
            str(m["model_id"]).strip(): m
            for m in models
            if isinstance(m, Mapping) and str(m.get("model_id") or "").strip()
        }
        if models is not None
        else None
    )
    aliases = resolve_slot_alias_map(by_id, alias_map)
    merged: dict[str, dict[str, Any]] = {}
    for k, v in (feedback.get("slot_outcomes") or {}).items():
        if isinstance(v, Mapping) and (raw_sid := str(k).strip()):
            sid = aliases.get(raw_sid, raw_sid)
            if sid not in merged or raw_sid == sid:
                merged[sid] = dict(v)
    usage = feedback.get("observed_usage")
    _merge_usage_rows(merged, usage.get("models") if isinstance(usage, Mapping) else None, aliases)
    return merged


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    try:
        return {
            str(row[1]).strip().lower() for row in conn.execute(f"PRAGMA table_info({table_name})")
        }
    except sqlite3.Error:
        return set()


def _build_dossier_select(cols: set[str]) -> str:
    trials_col = (
        "trial_count"
        if "trial_count" in cols
        else ("capability_runs" if "capability_runs" in cols else "0")
    )
    fields = (
        "slot_id",
        "upstream_model" if "upstream_model" in cols else "''",
        "pass_rate" if "pass_rate" in cols else "NULL",
        "p50_latency_ms" if "p50_latency_ms" in cols else "NULL",
        trials_col,
        "warm_p50_ms" if "warm_p50_ms" in cols else "NULL",
        "cold_load_p50_ms" if "cold_load_p50_ms" in cols else "NULL",
        "canonical_lineage" if "canonical_lineage" in cols else "NULL",
    )
    return f"SELECT {', '.join(fields)} FROM v_model_behavior_dossier"


def _row_from_dossier_tuple(raw: tuple[Any, ...]) -> dict[str, Any] | None:
    sid, up, rate, p50, trials, warm_ms, cold_ms, lin = raw
    clean_sid = str(sid or "").strip()
    if not clean_sid:
        return None
    warm_f = opt_pos_float(warm_ms)
    cold_f = opt_pos_float(cold_ms)
    p50_f = opt_pos_float(p50)
    overhead = (
        round(max(0.0, cold_f - warm_f), 1)
        if (warm_f is not None and cold_f is not None and cold_f > warm_f)
        else None
    )
    runs = max(0, int(trials or 0))
    return {
        "slot_id": clean_sid,
        "upstream_model": str(up or "").strip().lower() or None,
        "canonical_lineage": str(lin or "").strip() or None,
        "pass_rate": opt_float(rate),
        "latency_ms": warm_f if warm_f is not None else p50_f,
        "warm_p50_ms": warm_f,
        "cold_load_p50_ms": cold_f,
        "cold_load_overhead_ms": overhead,
        "capability_runs": runs,
        "sample_count": runs,
    }


def _dossier_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    cols = _table_columns(conn, "v_model_behavior_dossier")
    if "slot_id" not in cols:
        return []
    parsed = [_row_from_dossier_tuple(row) for row in conn.execute(_build_dossier_select(cols))]
    return [item for item in parsed if item is not None]


def _should_replace_slot_fallback(
    existing: Mapping[str, Any] | None, runs: int, pass_rate: float | None
) -> bool:
    if existing is None:
        return True
    prev_runs = int(existing.get("capability_runs") or 0)
    if runs != prev_runs:
        return runs > prev_runs
    return float(pass_rate or 0.0) > float(existing.get("pass_rate") or 0.0)


def _record_upstream_tokens(
    rows: dict[str, dict[str, Any]], key: str, up_k: str, avg_out: float
) -> None:
    slot_row = rows.setdefault(key, {})
    if up_k:
        by_up = slot_row.setdefault("by_upstream", {})
        by_up.setdefault(up_k, {})["avg_output_tokens"] = avg_out
        if slot_row.get("upstream_model") == up_k or "avg_output_tokens" not in slot_row:
            slot_row["avg_output_tokens"] = avg_out
    elif "avg_output_tokens" not in slot_row:
        slot_row["avg_output_tokens"] = avg_out


def _attach_output_tokens(conn: sqlite3.Connection, rows: dict[str, dict[str, Any]]) -> None:
    dim_cols = _table_columns(conn, "dim_models")
    if not dim_cols:
        return
    if "upstream_model" in dim_cols:
        tok_q = (
            "SELECT m.slot_id, m.upstream_model, AVG(t.output_tokens) FROM fact_trials t "
            "JOIN dim_models m ON m.model_sk = t.model_sk AND m.is_current = 1 "
            "WHERE COALESCE(t.passed, 0) = 1 GROUP BY m.slot_id, m.upstream_model"
        )
        for sid, up, avg_out in conn.execute(tok_q):
            key = str(sid or "").strip()
            if key and avg_out is not None:
                _record_upstream_tokens(rows, key, str(up or "").strip().lower(), float(avg_out))
        return
    tok_q = (
        "SELECT m.slot_id, AVG(t.output_tokens) FROM fact_trials t "
        "JOIN dim_models m ON m.model_sk = t.model_sk AND m.is_current = 1 "
        "WHERE COALESCE(t.passed, 0) = 1 GROUP BY m.slot_id"
    )
    for sid, avg_out in conn.execute(tok_q):
        if key := str(sid or "").strip():
            rows.setdefault(key, {})["avg_output_tokens"] = (
                float(avg_out) if avg_out is not None else None
            )


def _merge_dossier_row(
    rows: dict[str, dict[str, Any]], sid: str, up_k: str, entry: dict[str, Any]
) -> None:
    runs = int(entry["capability_runs"])
    existing = rows.get(sid)
    by_up = dict(existing.get("by_upstream") or {}) if existing else {}
    if up_k and _should_replace_slot_fallback(by_up.get(up_k), runs, entry["pass_rate"]):
        by_up[up_k] = dict(entry)
    if _should_replace_slot_fallback(existing, runs, entry["pass_rate"]):
        rows[sid] = {**entry, "by_upstream": by_up}
    elif existing is not None:
        existing["by_upstream"] = by_up


def warehouse_signals(
    path: Path | None, *, slot_alias_map: Mapping[str, str] | None = None
) -> dict[str, dict[str, Any]]:
    """Read pass rate, sample counts, warm/cold latency, and token averages read-only."""
    if path is None or not path.is_file():
        return {}
    rows: dict[str, dict[str, Any]] = {}
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        try:
            for item in _dossier_rows(conn):
                sid = str(item["slot_id"])
                up_k = str(item.get("upstream_model") or "").strip().lower()
                entry = {k: v for k, v in item.items() if k != "slot_id"}
                _merge_dossier_row(rows, sid, up_k, entry)
            _attach_output_tokens(conn, rows)
        finally:
            conn.close()
    except sqlite3.Error:
        return rows
    aliases = resolve_slot_alias_map(None, slot_alias_map)
    return canonicalize_signal_map(rows, aliases) if aliases else rows


def lookup_warehouse_signal(
    warehouse: Mapping[str, Mapping[str, Any]],
    slot_id: str,
    upstream_model: str | None = None,
) -> dict[str, Any]:
    """Resolve ``(slot_id, upstream_model)`` warehouse stats before falling back to slot level."""
    slot_row = warehouse.get(slot_id)
    if not isinstance(slot_row, Mapping):
        return {}
    by_up = slot_row.get("by_upstream")
    up_clean = (upstream_model or "").strip()
    if up_clean and isinstance(by_up, Mapping) and by_up:
        up_l = up_clean.lower()
        matched_row = by_up.get(up_l)
        if not isinstance(matched_row, Mapping) and (
            matched_tag := match_local_model_tag(up_clean, list(by_up))
        ):
            matched_row = by_up.get(matched_tag.lower())
        if isinstance(matched_row, Mapping):
            resolved = dict(matched_row)
            if "avg_output_tokens" not in resolved and "avg_output_tokens" in slot_row:
                resolved["avg_output_tokens"] = slot_row["avg_output_tokens"]
            return resolved
    return {k: v for k, v in slot_row.items() if k != "by_upstream"}


def feedback_signals(
    feedback: Mapping[str, Any] | None, *, slot_alias_map: Mapping[str, str] | None = None
) -> dict[str, dict[str, Any]]:
    """Index routing-feedback slot outcomes by canonical slot id."""
    outcomes = feedback.get("slot_outcomes") if isinstance(feedback, Mapping) else None
    if not isinstance(outcomes, Mapping):
        return {}
    raw = {str(k).strip(): dict(v) for k, v in outcomes.items() if isinstance(v, Mapping)}
    aliases = resolve_slot_alias_map(None, slot_alias_map)
    return canonicalize_signal_map(raw, aliases) if aliases else raw


def merge_empirical_slot_signals(  # noqa: PLR0913
    feedback: Mapping[str, Any] | None,
    *,
    models_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    warehouse: Mapping[str, Mapping[str, Any]] | None = None,
    warehouse_path: Path | str | None = None,
    calibrated_weights: Mapping[str, Mapping[str, Any]] | None = None,
    calibration_path: Path | str | None = None,
    slot_alias_map: Mapping[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Merge multi-sample warehouse, reward-calibration, and feedback signals per slot."""
    aliases = resolve_slot_alias_map(models_by_id, slot_alias_map)
    fb = feedback_signals(feedback, slot_alias_map=aliases)
    wh_raw = (
        warehouse
        if warehouse is not None
        else warehouse_signals(
            resolve_readonly_telemetry_path(
                warehouse_path,
                env_var=ANALYTICS_DB_PATH_ENV,
                default_path=DEFAULT_WAREHOUSE_PATH,
            ),
            slot_alias_map=aliases,
        )
    )
    wh = (
        canonicalize_signal_map(wh_raw, aliases)
        if aliases
        else {k: dict(v) for k, v in wh_raw.items()}
    )
    cal_raw = (
        calibrated_weights
        if calibrated_weights is not None
        else load_calibrated_slot_weights(calibration_path)
    )
    cal = (
        canonicalize_signal_map(cal_raw, aliases)
        if aliases
        else {k: dict(v) for k, v in cal_raw.items()}
    )
    slot_ids = list(dict.fromkeys([*(models_by_id or ()), *fb.keys(), *wh.keys(), *cal.keys()]))
    merged: dict[str, dict[str, Any]] = {}
    for sid in slot_ids:
        entry = (models_by_id or {}).get(sid)
        upstream = (
            str(entry.get("upstream_model") or "").strip() or None
            if isinstance(entry, Mapping)
            else None
        )
        row = merge_single_slot_signal(
            fb.get(sid, {}),
            lookup_warehouse_signal(wh, sid, upstream),
            lookup_calibrated_signal(cal, sid, upstream),
        )
        if row:
            merged[sid] = row
    return merged


def _provider_cache_match(entry: Mapping[str, Any], key: str, provider: str) -> bool:
    return not provider or provider in str(key) or str(entry.get("provider") or "") == provider


def discovered_models(cache: Mapping[str, Any], provider: str) -> list[str]:
    """Return discovered upstream model IDs for ``provider`` from the redacted cache."""
    return [model_id for model_id, _meta in discovered_model_entries(cache, provider)]


def discovered_model_entries(
    cache: Mapping[str, Any], provider: str
) -> list[tuple[str, dict[str, Any]]]:
    """Return discovered model IDs paired with compact ``discovered_model_metadata``."""
    providers = cache.get("providers") if isinstance(cache, Mapping) else None
    if not isinstance(providers, Mapping):
        return []
    found: dict[str, dict[str, Any]] = {}
    for key, entry in providers.items():
        if not isinstance(entry, Mapping) or not _provider_cache_match(entry, str(key), provider):
            continue
        models = entry.get("discovered_models")
        raw_meta = entry.get("discovered_model_metadata")
        meta_map = raw_meta if isinstance(raw_meta, Mapping) else {}
        if not isinstance(models, list):
            continue
        for item in models:
            model_id = str(item).strip()
            if not model_id or model_id in found:
                continue
            meta = meta_map.get(model_id) or meta_map.get(model_id.lower())
            found[model_id] = dict(meta) if isinstance(meta, Mapping) else {}
    return list(found.items())


__all__ = [
    "ANALYTICS_DB_PATH_ENV",
    "DEFAULT_FEEDBACK_PATH",
    "DEFAULT_PROVIDER_CACHE_TTL_SECONDS",
    "DEFAULT_PROVIDER_MODELS_CACHE_PATH",
    "DEFAULT_REWARD_CALIBRATION_PATH",
    "DEFAULT_WAREHOUSE_PATH",
    "REWARD_CALIBRATION_PATH_ENV",
    "discovered_model_entries",
    "discovered_models",
    "feedback_signals",
    "index_feedback_slots",
    "load_calibrated_slot_weights",
    "load_json_mapping",
    "load_provider_models_cache",
    "lookup_calibrated_signal",
    "lookup_warehouse_signal",
    "merge_empirical_slot_signals",
    "resolve_readonly_telemetry_path",
    "sample_count",
    "warehouse_signals",
]
