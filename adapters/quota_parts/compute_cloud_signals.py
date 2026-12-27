"""Read-only warehouse, feedback, and discovery-cache signals for the compute-cloud bench."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.onboarding_parts.slots import match_local_model_tag

DEFAULT_FEEDBACK_PATH = Path("ledger/routing_feedback.json")
DEFAULT_WAREHOUSE_PATH = Path("ledger/analytics/eval_warehouse.sqlite")


def load_json_mapping(path: Path | None) -> dict[str, Any]:
    """Load a JSON object from ``path``, returning an empty mapping when absent."""
    if path is None or not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    try:
        return {
            str(row[1]).strip().lower() for row in conn.execute(f"PRAGMA table_info({table_name})")
        }
    except sqlite3.Error:
        return set()


def _dossier_rows(conn: sqlite3.Connection) -> list[tuple[str, str, Any, Any, int]]:
    cols = _table_columns(conn, "v_model_behavior_dossier")
    if "upstream_model" in cols:
        query = (
            "SELECT slot_id, upstream_model, pass_rate, p50_latency_ms, trial_count "
            "FROM v_model_behavior_dossier"
        )
        return [
            (str(sid or "").strip(), str(up or "").strip().lower(), rate, lat, int(trials or 0))
            for sid, up, rate, lat, trials in conn.execute(query)
            if str(sid or "").strip()
        ]
    query = "SELECT slot_id, pass_rate, p50_latency_ms, trial_count FROM v_model_behavior_dossier"
    return [
        (str(sid or "").strip(), "", rate, lat, int(trials or 0))
        for sid, rate, lat, trials in conn.execute(query)
        if str(sid or "").strip()
    ]


def _should_replace_slot_fallback(
    existing: Mapping[str, Any] | None, runs: int, pass_rate: float | None
) -> bool:
    if existing is None:
        return True
    prev_runs = int(existing.get("capability_runs") or 0)
    if runs != prev_runs:
        return runs > prev_runs
    return float(pass_rate or 0.0) > float(existing.get("pass_rate") or 0.0)


def _attach_output_tokens(conn: sqlite3.Connection, rows: dict[str, dict[str, Any]]) -> None:
    dim_cols = _table_columns(conn, "dim_models")
    if "upstream_model" in dim_cols:
        tok_q = (
            "SELECT m.slot_id, m.upstream_model, AVG(t.output_tokens) FROM fact_trials t "
            "JOIN dim_models m ON m.model_sk = t.model_sk AND m.is_current = 1 "
            "WHERE COALESCE(t.passed, 0) = 1 GROUP BY m.slot_id, m.upstream_model"
        )
        for sid, up, avg_out in conn.execute(tok_q):
            key, up_k = str(sid or "").strip(), str(up or "").strip().lower()
            if not key or avg_out is None:
                continue
            slot_row = rows.setdefault(key, {})
            if up_k:
                by_up = slot_row.setdefault("by_upstream", {})
                by_up.setdefault(up_k, {})["avg_output_tokens"] = float(avg_out)
                if slot_row.get("upstream_model") == up_k or "avg_output_tokens" not in slot_row:
                    slot_row["avg_output_tokens"] = float(avg_out)
            elif "avg_output_tokens" not in slot_row:
                slot_row["avg_output_tokens"] = float(avg_out)
        return
    tok_q = (
        "SELECT m.slot_id, AVG(t.output_tokens) FROM fact_trials t "
        "JOIN dim_models m ON m.model_sk = t.model_sk AND m.is_current = 1 "
        "WHERE COALESCE(t.passed, 0) = 1 GROUP BY m.slot_id"
    )
    for sid, avg_out in conn.execute(tok_q):
        key = str(sid or "").strip()
        if key:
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


def warehouse_signals(path: Path | None) -> dict[str, dict[str, Any]]:
    """Read pass rate, sample counts, latency, and token averages indexed by slot and model."""
    if path is None or not path.is_file():
        return {}
    rows: dict[str, dict[str, Any]] = {}
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        try:
            for sid, up_k, rate, lat, runs in _dossier_rows(conn):
                entry = {
                    "upstream_model": up_k or None,
                    "pass_rate": float(rate) if rate is not None else None,
                    "latency_ms": float(lat) if lat is not None else None,
                    "capability_runs": runs,
                    "sample_count": runs,
                }
                _merge_dossier_row(rows, sid, up_k, entry)
            _attach_output_tokens(conn, rows)
        finally:
            conn.close()
    except sqlite3.Error:
        return rows
    return rows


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


def feedback_signals(feedback: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Index routing-feedback slot outcomes by slot id."""
    outcomes = feedback.get("slot_outcomes") if isinstance(feedback, Mapping) else None
    if not isinstance(outcomes, Mapping):
        return {}
    return {str(k).strip(): dict(v) for k, v in outcomes.items() if isinstance(v, Mapping)}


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


def sample_count(stats: Mapping[str, Any] | None) -> int:
    """Return empirical capability sample count from warehouse or feedback stats."""
    row = stats if isinstance(stats, Mapping) else {}
    for key in ("capability_runs", "sample_count", "trial_count"):
        raw = row.get(key)
        if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
            return raw
        if isinstance(raw, float) and raw >= 0.0:
            return int(raw)
    return 0


__all__ = [
    "DEFAULT_FEEDBACK_PATH",
    "DEFAULT_WAREHOUSE_PATH",
    "discovered_model_entries",
    "discovered_models",
    "feedback_signals",
    "load_json_mapping",
    "lookup_warehouse_signal",
    "sample_count",
    "warehouse_signals",
]
