"""Offline income-reach reward calibration reading derived analytics warehouse views."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import load_catalog_payload

from .backend import connect_warehouse
from .income_reach import (
    load_income_reach_policy,
    load_reach_outcomes,
    shape_income_reach_reward,
)
from .normalize import UNSPECIFIED, redact_event
from .outcome_profiles import resolve_active_outcome_profile
from .paths import (
    resolve_analytics_db_path,
    resolve_reach_outcomes_path,
    resolve_reward_calibration_path,
)

CALIBRATION_VIEWS: tuple[str, ...] = (
    "v_model_behavior_dossier",
    "v_skill_lift_pairs",
    "v_model_daily_drift",
)


def _rows_to_dicts(rows: Sequence[Any], columns: Sequence[str]) -> list[dict[str, Any]]:
    return [dict(zip(columns, row, strict=False)) for row in rows]


def read_warehouse_views(db_path: Path) -> dict[str, list[dict[str, Any]]]:
    """Read behavior dossier, skill-lift, and daily-drift views from the analytics warehouse."""
    if not db_path.is_file():
        raise FileNotFoundError(f"analytics warehouse path not found: {db_path}")
    conn = connect_warehouse(db_path)
    try:
        dossier_cols = (
            "slot_id",
            "provider",
            "upstream_model",
            "trial_count",
            "pass_rate",
            "avg_verbosity_ratio",
            "avg_latency_ms",
            "p50_latency_ms",
            "total_cost_usd",
            "infra_fault_count",
        )
        lift_cols = (
            "slot_id",
            "upstream_model",
            "skill_id",
            "skill_pass_rate",
            "baseline_pass_rate",
            "skill_lift_delta",
        )
        drift_cols = (
            "slot_id",
            "upstream_model",
            "day_utc",
            "trial_count",
            "pass_rate",
            "avg_latency_ms",
            "avg_cost_usd",
        )
        dossier = _rows_to_dicts(
            conn.fetchall(f"SELECT {', '.join(dossier_cols)} FROM v_model_behavior_dossier"),
            dossier_cols,
        )
        skill_lift = _rows_to_dicts(
            conn.fetchall(f"SELECT {', '.join(lift_cols)} FROM v_skill_lift_pairs"),
            lift_cols,
        )
        daily_drift = _rows_to_dicts(
            conn.fetchall(f"SELECT {', '.join(drift_cols)} FROM v_model_daily_drift"),
            drift_cols,
        )
    finally:
        conn.close()
    return {
        "v_model_behavior_dossier": dossier,
        "v_skill_lift_pairs": skill_lift,
        "v_model_daily_drift": daily_drift,
    }


def _load_slot_prior_weights(catalogs_dir: Path | None = None) -> dict[str, float]:
    root = catalogs_dir or Path("catalogs")
    payload, err = load_catalog_payload(root / "models.json")
    if err is not None or not isinstance(payload, Mapping):
        return {}
    raw_models = payload.get("models")
    if not isinstance(raw_models, list):
        return {}
    priors: dict[str, float] = {}
    for entry in raw_models:
        if not isinstance(entry, Mapping):
            continue
        slot_id = str(entry.get("model_id") or "").strip()
        raw_prior = entry.get("rl_prior_weight")
        if slot_id and isinstance(raw_prior, int | float) and not isinstance(raw_prior, bool):
            priors[slot_id] = float(raw_prior)
    return priors


def _lift_group_key(slot_id: str, upstream_model: str) -> str:
    return f"{slot_id}\0{upstream_model}" if upstream_model else slot_id


def _group_skill_lift(rows: Sequence[Mapping[str, Any]]) -> dict[str, list[float]]:
    grouped: dict[str, list[float]] = {}
    for row in rows:
        slot_id = str(row.get("slot_id") or "").strip()
        upstream = str(row.get("upstream_model") or "").strip()
        delta = row.get("skill_lift_delta")
        if slot_id and isinstance(delta, int | float) and not isinstance(delta, bool):
            grouped.setdefault(_lift_group_key(slot_id, upstream), []).append(float(delta))
    return grouped


def _group_drift_days(rows: Sequence[Mapping[str, Any]]) -> dict[str, list[str]]:
    grouped: dict[str, set[str]] = {}
    for row in rows:
        slot_id = str(row.get("slot_id") or "").strip()
        day = str(row.get("day_utc") or "").strip()
        if slot_id and day:
            grouped.setdefault(slot_id, set()).add(day)
    return {slot_id: sorted(days) for slot_id, days in grouped.items()}


def _group_outcomes_by_slot(rows: Sequence[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        slot_id = str(row.get("slot_id") or row.get("selected_model_id") or "").strip()
        if slot_id:
            grouped.setdefault(slot_id, []).append(dict(row))
    return grouped


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".reward_cal_", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _calibration_key(slot_id: str, upstream_model: str, existing: Mapping[str, Any]) -> str:
    if slot_id not in existing:
        return slot_id
    return f"{slot_id}[{upstream_model}]" if upstream_model else slot_id


def _filter_specified_dossier_rows(
    dossier_rows: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    valid: list[dict[str, Any]] = []
    skipped = 0
    for row in dossier_rows:
        sid = str(row.get("slot_id") or "").strip()
        if not sid or sid.lower() == UNSPECIFIED:
            skipped += 1
        else:
            valid.append(dict(row))
    valid.sort(
        key=lambda item: (
            str(item.get("slot_id") or ""),
            -max(0, int(item.get("trial_count") or 0)),
            str(item.get("upstream_model") or ""),
        )
    )
    return valid, skipped


def _calibrate_slot_entry(  # noqa: PLR0913
    row: Mapping[str, Any],
    *,
    total_trials: int,
    lift_by_slot: Mapping[str, list[float]],
    drift_by_slot: Mapping[str, list[str]],
    outcomes_by_slot: Mapping[str, list[dict[str, Any]]],
    priors: Mapping[str, float],
    eff_policy: Mapping[str, Any],
    outcomes_enabled: bool,
) -> tuple[str, str, dict[str, Any]]:
    slot_id = str(row.get("slot_id") or "").strip()
    upstream_model = str(row.get("upstream_model") or slot_id).strip() or slot_id
    trial_count = max(0, int(row.get("trial_count") or 0))
    lift_vals = lift_by_slot.get(_lift_group_key(slot_id, upstream_model), [])
    avg_lift = (sum(lift_vals) / len(lift_vals)) if lift_vals else None
    pass_rate = float(row.get("pass_rate") or 0.0)
    p50_raw = row.get("p50_latency_ms")
    avg_latency = float(row.get("avg_latency_ms") or 0.0)
    p50_latency = float(p50_raw) if isinstance(p50_raw, int | float) else avg_latency
    total_cost = float(row.get("total_cost_usd") or 0.0)
    slot_metrics = {
        "slot_id": slot_id,
        "provider": str(row.get("provider") or ""),
        "trial_count": trial_count,
        "pass_rate": pass_rate,
        "avg_latency_ms": avg_latency,
        "p50_latency_ms": p50_latency,
        "total_cost_usd": total_cost,
        "avg_skill_lift_delta": avg_lift,
        "infra_fault_count": max(0, int(row.get("infra_fault_count") or 0)),
    }
    empirical_propensity = (trial_count / total_trials) if total_trials > 0 else 1.0
    slot_outcomes = outcomes_by_slot.get(slot_id, ()) if outcomes_enabled else ()
    shaped = shape_income_reach_reward(
        slot_metrics,
        slot_outcomes,
        eff_policy,
        prior_weight=priors.get(slot_id, 0.5),
        propensity_score=empirical_propensity,
    )
    return (
        slot_id,
        upstream_model,
        {
            "slot_id": slot_id,
            "provider": str(row.get("provider") or UNSPECIFIED),
            "upstream_model": upstream_model,
            "trial_count": trial_count,
            "below_min_samples": bool(shaped["below_min_samples"]),
            "pass_rate": round(pass_rate, 6),
            "avg_latency_ms": round(avg_latency, 3),
            "p50_latency_ms": round(p50_latency, 3),
            "infra_fault_count": slot_metrics["infra_fault_count"],
            "total_cost_usd": round(total_cost, 6),
            "avg_skill_lift_delta": None if avg_lift is None else round(avg_lift, 6),
            "daily_drift_days": len(drift_by_slot.get(slot_id, ())),
            "propensity_score": shaped["income_reach_reward"]["propensity_score"],
            "prior_weight": shaped["prior_weight"],
            "weight_delta": shaped["weight_delta"],
            "calibrated_weight": shaped["calibrated_weight"],
            "outcome_count": shaped["outcome_count"],
            "income_reach_reward": shaped["income_reach_reward"],
        },
    )


def calibrate_income_reach_rewards(  # noqa: PLR0913
    *,
    analytics_db: Path | str | None = None,
    reach_outcomes: Path | str | None = None,
    calibration_out: Path | str | None = None,
    catalogs_dir: Path | None = None,
    outcome_profile: str | None = None,
    harness_id: str | None = None,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Compute bounded rewards from warehouse views and persist offline calibration."""
    db_path = resolve_analytics_db_path(analytics_db, catalogs_dir=catalogs_dir)
    outcomes_path = resolve_reach_outcomes_path(reach_outcomes, catalogs_dir=catalogs_dir)
    out_path = resolve_reward_calibration_path(calibration_out, catalogs_dir=catalogs_dir)
    policy = load_income_reach_policy(catalogs_dir=catalogs_dir)
    active_profile = resolve_active_outcome_profile(
        outcome_profile=outcome_profile,
        harness_id=harness_id,
        policy=policy,
        has_explicit_outcomes=reach_outcomes is not None,
        catalogs_dir=catalogs_dir,
    )
    eff_policy = {
        **policy,
        "actual_outcome_weights": dict(active_profile["weights"]),
        "outcome_metric_weights": dict(active_profile["weights"]),
        "technical_only": not bool(active_profile["enabled"]),
    }
    priors = _load_slot_prior_weights(catalogs_dir=catalogs_dir)
    views = read_warehouse_views(db_path)
    outcome_rows, malformed_outcomes = (
        load_reach_outcomes(
            outcomes_path, catalogs_dir=catalogs_dir, require_exists=reach_outcomes is not None
        )
        if active_profile["enabled"]
        else ([], 0)
    )
    lift_by_slot = _group_skill_lift(views["v_skill_lift_pairs"])
    drift_by_slot = _group_drift_days(views["v_model_daily_drift"])
    outcomes_by_slot = _group_outcomes_by_slot(outcome_rows)
    ordered_rows, skipped_unspecified = _filter_specified_dossier_rows(
        views["v_model_behavior_dossier"]
    )
    total_trials = sum(max(0, int(row.get("trial_count") or 0)) for row in ordered_rows)
    slot_calibrations: dict[str, dict[str, Any]] = {}
    for row in ordered_rows:
        slot_id, upstream_model, entry = _calibrate_slot_entry(
            row,
            total_trials=total_trials,
            lift_by_slot=lift_by_slot,
            drift_by_slot=drift_by_slot,
            outcomes_by_slot=outcomes_by_slot,
            priors=priors,
            eff_policy=eff_policy,
            outcomes_enabled=bool(active_profile["enabled"]),
        )
        slot_calibrations[_calibration_key(slot_id, upstream_model, slot_calibrations)] = entry

    timestamp = (now_utc or "").strip() or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    report: dict[str, Any] = {
        "status": "ok" if slot_calibrations else "empty",
        "mode": "income_reach_reward_calibration",
        "harness_id": active_profile["harness_id"],
        "mode_label": active_profile["mode_label"],
        "outcome_profile": active_profile["profile_name"],
        "outcome_profile_enabled": bool(active_profile["enabled"]),
        "calibrated_at_utc": timestamp,
        "policy_version": str(policy["policy_version"]),
        "min_samples_for_calibration": int(policy["min_samples_for_calibration"]),
        "safety_bounds": {
            "min_reward": float(policy["min_reward"]),
            "max_reward": float(policy["max_reward"]),
            "max_weight_delta": float(policy["max_weight_delta"]),
        },
        "analytics_db": str(db_path),
        "reach_outcomes_path": str(outcomes_path),
        "calibration_output_path": str(out_path),
        "views_read": list(CALIBRATION_VIEWS),
        "slots_calibrated": len(slot_calibrations),
        "skipped_unspecified_slots": skipped_unspecified,
        "outcomes_loaded": len(outcome_rows),
        "malformed_outcomes": malformed_outcomes,
        "slot_calibrations": slot_calibrations,
        "catalogs_mutated": False,
    }
    redacted = redact_event(report)
    _atomic_write_json(out_path, redacted)
    return redacted
