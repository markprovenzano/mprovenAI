"""Read-only warehouse, feedback, and discovery-cache signals for the compute-cloud bench."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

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


def warehouse_signals(path: Path | None) -> dict[str, dict[str, Any]]:
    """Read pass rate, latency, and passing output-token averages from the eval warehouse."""
    if path is None or not path.is_file():
        return {}
    rows: dict[str, dict[str, Any]] = {}
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        try:
            for sid, rate, lat in conn.execute(
                "SELECT slot_id, pass_rate, p50_latency_ms FROM v_model_behavior_dossier"
            ):
                key = str(sid or "").strip()
                if key:
                    rows[key] = {
                        "pass_rate": float(rate) if rate is not None else None,
                        "latency_ms": float(lat) if lat is not None else None,
                    }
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
        finally:
            conn.close()
    except sqlite3.Error:
        return rows
    return rows


def feedback_signals(feedback: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Index routing-feedback slot outcomes by slot id."""
    outcomes = feedback.get("slot_outcomes") if isinstance(feedback, Mapping) else None
    if not isinstance(outcomes, Mapping):
        return {}
    return {str(k).strip(): dict(v) for k, v in outcomes.items() if isinstance(v, Mapping)}


def discovered_models(cache: Mapping[str, Any], provider: str) -> list[str]:
    """Return discovered upstream model IDs for ``provider`` from the redacted cache."""
    providers = cache.get("providers") if isinstance(cache, Mapping) else None
    if not isinstance(providers, Mapping):
        return []
    found: list[str] = []
    for key, entry in providers.items():
        matched = isinstance(entry, Mapping) and (
            not provider or provider in str(key) or str(entry.get("provider") or "") == provider
        )
        models = entry.get("discovered_models") if matched else None
        if isinstance(models, list):
            found.extend(str(item).strip() for item in models if str(item).strip())
    return list(dict.fromkeys(found))


__all__ = [
    "DEFAULT_FEEDBACK_PATH",
    "DEFAULT_WAREHOUSE_PATH",
    "discovered_models",
    "feedback_signals",
    "load_json_mapping",
    "warehouse_signals",
]
