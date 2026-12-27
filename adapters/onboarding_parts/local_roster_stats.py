"""Read-only warehouse and routing-feedback stats loaders for local Ollama roster hygiene."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.model_check_parts.model_lineage import (
    is_local_runtime_host,
    normalize_model_lineage,
)
from adapters.onboarding_parts.slots import match_local_model_tag

ANALYTICS_DB_PATH_ENV = "MPROVEN_ANALYTICS_DB_PATH"
_DEFAULT_WAREHOUSE_CANDIDATES: tuple[Path, ...] = (
    Path("ledger/analytics/eval_warehouse.sqlite"),
    Path("ledger/analytics/eval_warehouse.duckdb"),
)


def resolve_warehouse_path(workspace: Path, explicit: Path | str | None) -> Path | None:
    """Resolve an existing analytics warehouse DB path isolated from live ledger in unit tests."""
    if explicit is not None:
        return Path(explicit) if Path(explicit).is_file() else None
    if env := os.environ.get(ANALYTICS_DB_PATH_ENV, "").strip():
        return Path(env) if Path(env).is_file() else None
    if "unittest" in sys.modules:
        return None
    return next(
        (workspace / rel for rel in _DEFAULT_WAREHOUSE_CANDIDATES if (workspace / rel).is_file()),
        None,
    )


def load_warehouse_local_stats(db_path: Path | None) -> dict[str, dict[str, Any]]:
    """Read local-host empirical pass rate and warm/P50 latency from ``eval_warehouse``."""
    if db_path is None or not db_path.is_file():
        return {}
    from adapters.analytics_parts.backend import connect_warehouse  # noqa: PLC0415

    try:
        conn = connect_warehouse(db_path)
    except Exception:  # noqa: BLE001
        return {}
    try:
        rows = list(
            conn.fetchall(
                "SELECT slot_id, provider, upstream_model, trial_count, pass_rate, "
                "p50_latency_ms, warm_p50_ms FROM v_model_behavior_dossier"
            )
        )
    except Exception:  # noqa: BLE001
        rows = []
    finally:
        conn.close()
    by_tag: dict[str, dict[str, Any]] = {}
    for sid, prov, up, trials, pr, p50, warm in rows:
        sid_s = str(sid or "").strip()
        key, n = str(up or "").strip().lower(), max(0, int(trials or 0))
        if not is_local_runtime_host(prov, slot_id=sid_s):
            continue
        store_key = key or (f"slot:{sid_s}" if sid_s else "")
        if not store_key or (store_key in by_tag and n <= int(by_tag[store_key]["samples"])):
            continue
        lat = warm if warm is not None else p50
        by_tag[store_key] = {
            "slot_id": sid_s,
            "samples": n,
            "pass_rate": round(float(pr or 0.0), 4),
            "warm_p50_ms": round(float(lat), 1) if lat is not None else None,
            "source": "eval_warehouse",
        }
    return by_tag


def _feedback_entry(
    slot_id: str, row: Mapping[str, Any], local_ids: set[str]
) -> tuple[str, dict[str, Any]] | None:
    sid_s = slot_id.strip()
    prov = str(row.get("provider") or "").strip() or None
    if sid_s not in local_ids and not is_local_runtime_host(prov, slot_id=sid_s):
        return None
    up = str(row.get("upstream_model") or "").strip().lower()
    store_key = up or (f"slot:{sid_s}" if sid_s else "")
    if not store_key:
        return None
    lat = row.get("warm_p50_ms") or row.get("median_latency_ms")
    return store_key, {
        "slot_id": sid_s,
        "samples": max(0, int(row.get("sample_count") or 0)),
        "pass_rate": round(float(row.get("pass_rate") or 0.0), 4),
        "warm_p50_ms": round(float(lat), 1) if isinstance(lat, int | float) else None,
        "source": "routing_feedback",
    }


def load_feedback_local_stats(
    feedback_path: Path | None, *, local_slot_ids: set[str] | None = None
) -> dict[str, dict[str, Any]]:
    """Read fallback local-slot pass rate and latency from ``routing_feedback.json``."""
    if feedback_path is None or not feedback_path.is_file():
        return {}
    try:
        doc = json.loads(feedback_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    outcomes = doc.get("slot_outcomes") if isinstance(doc, Mapping) else None
    if not isinstance(outcomes, Mapping):
        return {}
    local_ids = local_slot_ids or set()
    by_tag: dict[str, dict[str, Any]] = {}
    for slot_id, row in outcomes.items():
        if isinstance(row, Mapping) and (parsed := _feedback_entry(str(slot_id), row, local_ids)):
            by_tag[parsed[0]] = parsed[1]
    return by_tag


def _fallback_candidates(
    store: Mapping[str, dict[str, Any]],
    tag: str,
    tag_keys: list[str],
    slot_ids: set[str],
) -> list[dict[str, Any]]:
    if (lineage := normalize_model_lineage(tag)) and (
        matched := [dict(store[k]) for k in tag_keys if normalize_model_lineage(k) == lineage]
    ):
        return matched
    if not slot_ids:
        return []
    return [
        dict(row)
        for k, row in store.items()
        if str(row.get("slot_id") or "").strip() in slot_ids
        or (k.startswith("slot:") and k[5:] in slot_ids)
    ]


def _best_matching_entry(
    store: Mapping[str, dict[str, Any]],
    tag: str,
    slot_ids: set[str],
) -> dict[str, Any] | None:
    key = tag.strip().lower()
    if key in store:
        return dict(store[key])
    tag_keys = [k for k in store if not k.startswith("slot:")]
    if (matched := match_local_model_tag(tag, tag_keys)) and matched.lower() in store:
        return dict(store[matched.lower()])
    candidates = _fallback_candidates(store, tag, tag_keys, slot_ids)
    if not candidates:
        return None
    candidates.sort(key=lambda r: (-int(r.get("samples") or 0), -float(r.get("pass_rate") or 0.0)))
    return candidates[0]


def lookup_tag_stats(
    tag: str,
    wh: Mapping[str, dict[str, Any]],
    fb: Mapping[str, dict[str, Any]],
    *,
    slot_ids: Any = (),
) -> dict[str, Any]:
    """Look up empirical stats for ``tag`` via exact/tag/lineage/slot-id match."""
    ref_slots = {str(s).strip() for s in (slot_ids or ()) if str(s).strip()}
    for store in (wh, fb):
        if found := _best_matching_entry(store, tag, ref_slots):
            return found
    return {"samples": 0, "pass_rate": None, "warm_p50_ms": None, "source": "none"}


def _record_ref(refs: dict[str, list[str]], raw_tag: Any, slot_id: str) -> None:
    if isinstance(raw_tag, str) and raw_tag.strip() and slot_id:
        bucket = refs.setdefault(raw_tag.strip().lower(), [])
        if slot_id not in bucket:
            bucket.append(slot_id)


def collect_referenced_local_slots(
    models_catalog: Mapping[str, Any],
    onboarding_profiles: Mapping[str, Any],
    local_discovery: Mapping[str, Any] | None = None,
) -> dict[str, list[str]]:
    """Collect active local catalog and runtime-resolved slot references keyed by tag."""
    refs: dict[str, list[str]] = {}
    default_ups = {
        str(p.get("entity_id") or "").strip(): str(p.get("default_upstream_model") or "").strip()
        for p in (onboarding_profiles.get("profiles") or ())
        if isinstance(p, Mapping)
        and str(p.get("entity_catalog") or "") == "models.json"
        and str(p.get("entity_id") or "").strip()
        and str(p.get("default_upstream_model") or "").strip()
    }
    for entry in models_catalog.get("models") or ():
        if not isinstance(entry, Mapping) or str(entry.get("status") or "").lower() == "paused":
            continue
        sid = str(entry.get("model_id") or "").strip()
        if not sid or not is_local_runtime_host(
            str(entry.get("provider") or ""),
            slot_id=sid,
            endpoint_url=str(entry.get("endpoint_url") or "") or None,
        ):
            continue
        _record_ref(refs, entry.get("upstream_model"), sid)
        _record_ref(refs, default_ups.get(sid), sid)
    resolved = (
        local_discovery.get("resolved_local_models")
        if isinstance(local_discovery, Mapping)
        else None
    )
    if isinstance(resolved, Mapping):
        for sid, tag in resolved.items():
            _record_ref(refs, tag, str(sid).strip())
    return refs


def matching_slot_refs(tag: str, refs_by_tag: Mapping[str, list[str]]) -> list[str]:
    """Return sorted slot IDs referencing ``tag`` directly or by canonical model lineage."""
    slots: list[str] = []
    lineage = normalize_model_lineage(tag)
    for ref_tag, ref_slots in refs_by_tag.items():
        if match_local_model_tag(tag, [ref_tag]) is not None or (
            lineage and normalize_model_lineage(ref_tag) == lineage
        ):
            slots.extend(sid for sid in ref_slots if sid not in slots)
    return sorted(slots)


__all__ = [
    "ANALYTICS_DB_PATH_ENV",
    "collect_referenced_local_slots",
    "load_feedback_local_stats",
    "load_warehouse_local_stats",
    "lookup_tag_stats",
    "matching_slot_refs",
    "resolve_warehouse_path",
]
