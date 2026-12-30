"""Read-only reward-calibration weight loader and empirical slot signal merger."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.onboarding_parts.slots import match_local_model_tag
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import build_legacy_slot_alias_map

DEFAULT_REWARD_CALIBRATION_PATH = Path("ledger/analytics/reward_calibration.json")
ANALYTICS_DB_PATH_ENV = "MPROVEN_ANALYTICS_DB_PATH"
REWARD_CALIBRATION_PATH_ENV = "MPROVEN_REWARD_CALIBRATION_PATH"


def resolve_readonly_telemetry_path(
    explicit: Path | str | None,
    *,
    env_var: str,
    default_path: Path,
) -> Path | None:
    """Resolve an explicit, env-overridden, or live ledger path while isolating unit tests."""
    if explicit is not None:
        text = str(explicit).strip()
        return Path(text) if text else None
    if override := os.environ.get(env_var, "").strip():
        return Path(override)
    if "unittest" in sys.modules:
        return None
    return default_path


def load_json_mapping(path: Path | None) -> dict[str, Any]:
    """Load a JSON object from ``path``, returning an empty mapping when absent."""
    if path is None or not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def opt_float(val: Any) -> float | None:
    """Parse a non-boolean float value when present."""
    if isinstance(val, bool) or not isinstance(val, int | float):
        return None
    return float(val)


def opt_pos_float(val: Any) -> float | None:
    """Parse a positive non-boolean float value when present."""
    parsed = opt_float(val)
    return parsed if parsed is not None and parsed > 0.0 else None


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


def _build_calibrated_entry(raw_key: str, raw_entry: Mapping[str, Any]) -> dict[str, Any] | None:
    sid = str(raw_entry.get("slot_id") or raw_key.split("[", 1)[0]).strip()
    weight = opt_float(raw_entry.get("calibrated_weight"))
    if not sid or weight is None:
        return None
    up_k = str(raw_entry.get("upstream_model") or "").strip().lower()
    trials = max(0, int(raw_entry.get("trial_count") or 0))
    return {
        "slot_id": sid,
        "upstream_model": up_k or None,
        "calibrated_weight": weight,
        "prior_weight": opt_float(raw_entry.get("prior_weight")),
        "weight_delta": opt_float(raw_entry.get("weight_delta")),
        "trial_count": trials,
        "below_min_samples": bool(raw_entry.get("below_min_samples", False)),
        "pass_rate": opt_float(raw_entry.get("pass_rate")),
        "p50_latency_ms": opt_pos_float(raw_entry.get("p50_latency_ms")),
    }


def load_calibrated_slot_weights(
    calibration_path: Path | str | None = None,
) -> dict[str, dict[str, Any]]:
    """Read offline reward-calibration weights read-only, isolated during unit tests."""
    resolved = resolve_readonly_telemetry_path(
        calibration_path,
        env_var=REWARD_CALIBRATION_PATH_ENV,
        default_path=DEFAULT_REWARD_CALIBRATION_PATH,
    )
    raw_cals = load_json_mapping(resolved).get("slot_calibrations")
    if not isinstance(raw_cals, Mapping):
        return {}
    indexed: dict[str, dict[str, Any]] = {}
    for raw_key, raw_entry in raw_cals.items():
        if not isinstance(raw_entry, Mapping):
            continue
        entry = _build_calibrated_entry(str(raw_key), raw_entry)
        if entry is None:
            continue
        sid = str(entry["slot_id"])
        up_k = str(entry.get("upstream_model") or "")
        existing = indexed.get(sid)
        by_up = dict(existing.get("by_upstream") or {}) if existing else {}
        if up_k:
            by_up[up_k] = dict(entry)
        replace = existing is None or (
            str(raw_key).strip() == sid
            and int(existing.get("trial_count") or 0) <= int(entry["trial_count"])
        )
        if replace:
            indexed[sid] = {**entry, "by_upstream": by_up}
        elif existing is not None:
            existing["by_upstream"] = by_up
    return indexed


def lookup_calibrated_signal(
    calibrated: Mapping[str, Mapping[str, Any]],
    slot_id: str,
    upstream_model: str | None = None,
) -> dict[str, Any]:
    """Resolve ``(slot_id, upstream_model)`` calibrated weight before falling back to slot level."""
    slot_row = calibrated.get(slot_id)
    if not isinstance(slot_row, Mapping):
        return {}
    by_up = slot_row.get("by_upstream")
    up_clean = (upstream_model or "").strip()
    if up_clean and isinstance(by_up, Mapping) and by_up:
        up_l = up_clean.lower()
        matched = by_up.get(up_l)
        if not isinstance(matched, Mapping) and (
            matched_tag := match_local_model_tag(up_clean, list(by_up))
        ):
            matched = by_up.get(matched_tag.lower())
        if isinstance(matched, Mapping):
            return dict(matched)
    return {k: v for k, v in slot_row.items() if k != "by_upstream"}


def _apply_warehouse_fields(merged: dict[str, Any], wh_row: Mapping[str, Any], fb_n: int) -> None:
    wh_n = sample_count(wh_row)
    prefer_wh = wh_n > 0 and (wh_n >= fb_n or fb_n <= 1 or merged.get("pass_rate") is None)
    if prefer_wh and wh_row.get("pass_rate") is not None:
        merged["pass_rate"] = float(wh_row["pass_rate"])
        merged["capability_runs"] = wh_n
        merged["sample_count"] = wh_n
    elif "sample_count" not in merged and wh_n > 0:
        merged["capability_runs"] = wh_n
        merged["sample_count"] = wh_n
    for key in ("warm_p50_ms", "cold_load_p50_ms", "cold_load_overhead_ms"):
        if (val := opt_pos_float(wh_row.get(key))) is not None:
            merged[key] = val
    if (warm := opt_pos_float(wh_row.get("warm_p50_ms"))) is not None:
        merged["latency_ms"] = warm
    elif (lat := opt_pos_float(wh_row.get("latency_ms"))) is not None and (
        prefer_wh or opt_pos_float(merged.get("latency_ms")) is None
    ):
        merged["latency_ms"] = lat
    if (toks := opt_pos_float(wh_row.get("avg_output_tokens"))) is not None:
        merged["avg_output_tokens"] = toks
    if wh_row.get("canonical_lineage") and not merged.get("canonical_lineage"):
        merged["canonical_lineage"] = wh_row["canonical_lineage"]


def _apply_calibrated_fields(merged: dict[str, Any], cal_row: Mapping[str, Any]) -> None:
    if not cal_row or bool(cal_row.get("below_min_samples", False)):
        return
    if (w := opt_float(cal_row.get("calibrated_weight"))) is not None:
        merged["calibrated_weight"] = w
    if merged.get("pass_rate") is None and cal_row.get("pass_rate") is not None:
        merged["pass_rate"] = float(cal_row["pass_rate"])
    if sample_count(merged) == 0 and int(cal_row.get("trial_count") or 0) > 0:
        merged["sample_count"] = int(cal_row["trial_count"])


def merge_single_slot_signal(
    fb_row: Mapping[str, Any],
    wh_row: Mapping[str, Any],
    cal_row: Mapping[str, Any],
) -> dict[str, Any]:
    """Combine feedback, multi-sample warehouse, and reward-calibration rows for one slot."""
    merged = dict(fb_row)
    if wh_row:
        _apply_warehouse_fields(merged, wh_row, sample_count(fb_row))
    _apply_calibrated_fields(merged, cal_row)
    return merged


def resolve_slot_alias_map(
    models_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    slot_alias_map: Mapping[str, str] | None = None,
    *,
    catalogs_dir: Path | None = None,
) -> dict[str, str]:
    """Resolve ``{legacy_slot_id: canonical_slot_id}`` from explicit map, models, or catalog."""
    if isinstance(slot_alias_map, Mapping):
        return {
            str(k).strip(): str(v).strip()
            for k, v in slot_alias_map.items()
            if str(k).strip() and str(v).strip()
        }
    if isinstance(models_by_id, Mapping) and models_by_id:
        return build_legacy_slot_alias_map(list(models_by_id.values()))
    payload, err = load_catalog_payload((catalogs_dir or Path("catalogs")) / "models.json")
    return build_legacy_slot_alias_map(payload) if err is None and payload is not None else {}


_ALIAS_FALLBACK_KEYS: tuple[str, ...] = (
    "warm_p50_ms",
    "cold_load_p50_ms",
    "cold_load_overhead_ms",
    "latency_ms",
    "avg_output_tokens",
    "canonical_lineage",
    "calibrated_weight",
)


def _merge_upstream_maps(old_up: Any, new_up: Any) -> dict[str, Any] | None:
    if not isinstance(old_up, Mapping) and not isinstance(new_up, Mapping):
        return None
    merged_up = dict(old_up) if isinstance(old_up, Mapping) else {}
    if isinstance(new_up, Mapping):
        for up_k, up_row in new_up.items():
            if not isinstance(up_row, Mapping):
                continue
            prev = merged_up.get(up_k)
            merged_up[up_k] = (
                _combine_alias_rows(prev, up_row) if isinstance(prev, Mapping) else dict(up_row)
            )
    return merged_up


def _combine_alias_rows(existing: Mapping[str, Any], incoming: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(existing)
    n_old, n_new = sample_count(existing), sample_count(incoming)
    r_old, r_new = opt_float(existing.get("pass_rate")), opt_float(incoming.get("pass_rate"))
    if n_old + n_new > 0 and r_old is not None and r_new is not None:
        out["pass_rate"] = round((r_old * n_old + r_new * n_new) / float(n_old + n_new), 6)
        out["sample_count"] = n_old + n_new
        if "capability_runs" in existing or "capability_runs" in incoming:
            out["capability_runs"] = n_old + n_new
    elif n_new > n_old or (r_old is None and r_new is not None):
        out.update({k: v for k, v in incoming.items() if k != "by_upstream"})
    for key in _ALIAS_FALLBACK_KEYS:
        if out.get(key) is None and incoming.get(key) is not None:
            out[key] = incoming[key]
    if (
        merged_up := _merge_upstream_maps(existing.get("by_upstream"), incoming.get("by_upstream"))
    ) is not None:
        out["by_upstream"] = merged_up
    return out


def canonicalize_signal_map(
    rows: Mapping[str, Mapping[str, Any]],
    alias_map: Mapping[str, str],
) -> dict[str, dict[str, Any]]:
    """Merge legacy-keyed telemetry rows onto their canonical ``model_id`` keys."""
    if not rows:
        return {}
    canonical: dict[str, dict[str, Any]] = {}
    for raw_sid, raw_row in rows.items():
        if not isinstance(raw_row, Mapping):
            continue
        sid = alias_map.get(raw_sid, raw_sid)
        row = dict(raw_row)
        if sid in canonical:
            canonical[sid] = _combine_alias_rows(canonical[sid], row)
        else:
            canonical[sid] = row
    return canonical


__all__ = [
    "ANALYTICS_DB_PATH_ENV",
    "DEFAULT_REWARD_CALIBRATION_PATH",
    "REWARD_CALIBRATION_PATH_ENV",
    "canonicalize_signal_map",
    "load_calibrated_slot_weights",
    "load_json_mapping",
    "lookup_calibrated_signal",
    "merge_single_slot_signal",
    "opt_float",
    "opt_pos_float",
    "resolve_readonly_telemetry_path",
    "resolve_slot_alias_map",
    "sample_count",
]
