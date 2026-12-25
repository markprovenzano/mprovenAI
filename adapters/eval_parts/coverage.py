"""Read-only eval coverage reader over analytics DB, JSONL traces, and routing feedback."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adapters.analytics_parts.backend import connect_warehouse
from adapters.analytics_parts.paths import ANALYTICS_DB_PATH_ENV
from adapters.analytics_parts.trial_class import canary_passed_flag, classify_infra_fault
from adapters.model_check_parts.feedback_routing import (
    DEFAULT_ROUTING_FEEDBACK_PATH,
    load_routing_feedback,
)

from .runtime_policy import (
    CoverageTargetingPolicy,
    extract_role_and_skill,
    load_coverage_targeting_policy,
    parse_json_mapping,
)

_TRACE_ENV = "MPROVEN_EVAL_TRACE_PATH"
_FEEDBACK_ENV = "MPROVEN_ROUTING_FEEDBACK_PATH"
_DEFAULT_TRACE_PATH = Path("ledger/eval_traces.jsonl")
_DEFAULT_DB_CANDIDATES = (
    Path("ledger/analytics/eval_warehouse.duckdb"),
    Path("ledger/analytics/eval_warehouse.sqlite"),
)


@dataclass
class CellCoverage:
    """Empirical coverage and calibration status for one ``(slot, model, role, skill)`` cell."""

    samples: int = 0
    passed: int = 0
    rubber_stamps: int = 0
    false_positives: int = 0
    needs_calibration: bool = False

    @property
    def pass_rate(self) -> float:
        return round(self.passed / self.samples, 4) if self.samples > 0 else 0.0

    @property
    def rubber_stamp_rate(self) -> float:
        return round(self.rubber_stamps / self.samples, 4) if self.samples > 0 else 0.0

    @property
    def false_positive_rate(self) -> float:
        return round(self.false_positives / self.samples, 4) if self.samples > 0 else 0.0


@dataclass
class CoverageSnapshot:
    """Read-only snapshot of completed capability samples and calibration weaknesses."""

    source: str = "empty"
    has_history: bool = False
    model_counts: dict[tuple[str, str], int] = field(default_factory=dict)
    tag_counts: dict[str, int] = field(default_factory=dict)
    cell_stats: dict[tuple[str, str, str, str], CellCoverage] = field(default_factory=dict)
    slot_stats: dict[str, CellCoverage] = field(default_factory=dict)
    catalogs_mutated: bool = False

    def model_sample_count(self, slot_id: str, upstream_model: str | None = None) -> int:
        """Return completed capability sample count for ``(slot_id, upstream_model)``."""
        sid = slot_id.strip()
        up_l = (upstream_model or "").strip().lower()
        if up_l:
            if (sid, up_l) in self.model_counts:
                return self.model_counts[(sid, up_l)]
            if up_l in self.tag_counts:
                return self.tag_counts[up_l]
            return 0
        slot_cov = self.slot_stats.get(sid)
        return slot_cov.samples if slot_cov is not None else 0

    def local_tag_sample_counts(self) -> dict[Any, int]:
        """Return combined ``(slot_id, tag)`` and ``tag`` counts for local tag ordering."""
        return {**self.tag_counts, **self.model_counts}

    def cell(
        self, slot_id: str, upstream_model: str | None, role_id: str | None, skill_id: str | None
    ) -> CellCoverage | None:
        """Look up cell stats by exact key, falling back to model-level or slot-level stats."""
        sid, up_l = slot_id.strip(), (upstream_model or "").strip().lower()
        role, skill = (role_id or "").strip(), (skill_id or "").strip()
        for key in ((sid, up_l, role, skill), (sid, "", role, skill), (sid, up_l, "", "")):
            if key in self.cell_stats:
                return self.cell_stats[key]
        return self.slot_stats.get(sid) if not up_l else None


def _record_sample(  # noqa: PLR0913
    snap: CoverageSnapshot,
    *,
    slot_id: str,
    upstream: str,
    role_id: str,
    skill_id: str,
    passed: int,
    rubber_stamped: bool = False,
    false_positive: bool = False,
    needs_calibration: bool = False,
    weight: int = 1,
) -> None:
    sid, up_l = slot_id.strip(), upstream.strip().lower()
    if not sid:
        return
    snap.has_history = True
    if up_l:
        snap.model_counts[(sid, up_l)] = snap.model_counts.get((sid, up_l), 0) + weight
        snap.tag_counts[up_l] = snap.tag_counts.get(up_l, 0) + weight
    for target_map, key in (
        (snap.cell_stats, (sid, up_l, role_id.strip(), skill_id.strip())),
        (snap.cell_stats, (sid, up_l, "", "")),
        (snap.slot_stats, sid),
    ):
        cell = target_map.setdefault(key, CellCoverage())  # type: ignore[arg-type]
        cell.samples += weight
        cell.passed += passed
        if rubber_stamped:
            cell.rubber_stamps += weight
        if false_positive:
            cell.false_positives += weight
        if needs_calibration:
            cell.needs_calibration = True


def _finalize_calibration_flags(snap: CoverageSnapshot, policy: CoverageTargetingPolicy) -> None:
    for cell in (*snap.cell_stats.values(), *snap.slot_stats.values()):
        if cell.samples <= 0:
            continue
        if (
            cell.rubber_stamp_rate >= policy.weak_rubber_stamp_floor
            or cell.false_positive_rate >= policy.weak_false_positive_floor
        ):
            cell.needs_calibration = True


def _resolve_existing_db(explicit: Path | str | None) -> Path | None:
    if explicit is not None:
        p = Path(explicit)
        return p if p.is_file() else None
    if env := os.environ.get(ANALYTICS_DB_PATH_ENV, "").strip():
        p = Path(env)
        return p if p.is_file() else None
    if "unittest" in sys.modules:
        return None
    return next((cand for cand in _DEFAULT_DB_CANDIDATES if cand.is_file()), None)


def _load_from_analytics_db(
    db_path: Path, policy: CoverageTargetingPolicy
) -> CoverageSnapshot | None:
    snap = CoverageSnapshot(source="analytics_db")
    try:
        conn = connect_warehouse(db_path)
    except Exception:  # noqa: BLE001
        return None
    try:
        rows = conn.fetchall(
            "SELECT m.slot_id, m.upstream_model, COALESCE(c.case_id, ''), t.passed, "
            "COALESCE(b.skill_id, ''), COALESCE(p.payload_text, '') FROM fact_trials t "
            "JOIN dim_models m ON m.model_sk = t.model_sk "
            "LEFT JOIN dim_cases c ON c.case_sk = t.case_sk "
            "LEFT JOIN bridge_trial_skills b ON b.trial_sk = t.trial_sk "
            "LEFT JOIN dim_payloads p ON p.payload_sha256 = t.payload_sha256 "
            "WHERE COALESCE(t.is_capability_trial, 1) = 1 "
            "AND COALESCE(t.excluded_from_capability, 0) = 0"
        )
        for sid, up, cid, passed, b_skill, raw_payload in rows:
            payload = parse_json_mapping(raw_payload)
            role_id, p_skill = extract_role_and_skill(str(cid or ""), payload)
            lift = payload.get("skill_lift_telemetry")
            lift_map = lift if isinstance(lift, Mapping) else {}
            delta = lift_map.get("skill_lift_delta")
            _record_sample(
                snap,
                slot_id=str(sid or ""),
                upstream=str(up or ""),
                role_id=role_id,
                skill_id=str(b_skill or "").strip() or p_skill,
                passed=1 if int(passed or 0) > 0 else 0,
                rubber_stamped=bool(lift_map.get("rubber_stamped")),
                false_positive=bool(lift_map.get("false_positive")),
                needs_calibration=isinstance(delta, int | float) and float(delta) <= 0.0,
            )
    except Exception:  # noqa: BLE001
        return None
    finally:
        conn.close()
    _finalize_calibration_flags(snap, policy)
    return snap if snap.has_history else None


def _resolve_existing_file(
    explicit: Path | str | None, env_key: str, default_path: Path
) -> Path | None:
    if explicit is not None:
        p = Path(explicit)
        return p if p.is_file() else None
    if env := os.environ.get(env_key, "").strip():
        p = Path(env)
        return p if p.is_file() else None
    if "unittest" in sys.modules:
        return None
    return default_path if default_path.is_file() else None


def _ingest_trace_record(snap: CoverageSnapshot, rec: Mapping[str, Any]) -> None:
    if classify_infra_fault(rec)[0]:
        return
    raw_vp = rec.get("version_provenance")
    vp: Mapping[str, Any] = raw_vp if isinstance(raw_vp, Mapping) else {}
    sid = str(rec.get("selected_model_id") or rec.get("slot_id") or "").strip()
    up = str(vp.get("upstream_model") or rec.get("upstream_model") or "").strip()
    role_id, skill_id = extract_role_and_skill(
        str(vp.get("case_id") or rec.get("case_id") or ""), rec
    )
    canary_ok = canary_passed_flag(rec)
    passed = (
        canary_ok
        if canary_ok is not None
        else (1 if str(rec.get("status") or "") in {"committed", "reviewed", "ok"} else 0)
    )
    lift = rec.get("skill_lift_telemetry")
    lift_map = lift if isinstance(lift, Mapping) else {}
    delta = lift_map.get("skill_lift_delta")
    _record_sample(
        snap,
        slot_id=sid,
        upstream=up,
        role_id=role_id,
        skill_id=skill_id,
        passed=passed,
        rubber_stamped=bool(lift_map.get("rubber_stamped")),
        false_positive=bool(lift_map.get("false_positive")),
        needs_calibration=isinstance(delta, int | float) and float(delta) <= 0.0,
    )


def _load_from_traces(trace_path: Path, policy: CoverageTargetingPolicy) -> CoverageSnapshot | None:
    snap = CoverageSnapshot(source="eval_traces")
    try:
        lines = trace_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for raw in lines:
        if not (text := raw.strip()):
            continue
        try:
            rec = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, Mapping):
            _ingest_trace_record(snap, rec)
    _finalize_calibration_flags(snap, policy)
    return snap if snap.has_history else None


def _load_from_feedback(
    feedback: Mapping[str, Any], policy: CoverageTargetingPolicy
) -> CoverageSnapshot | None:
    snap = CoverageSnapshot(source="routing_feedback")
    outcomes = feedback.get("slot_outcomes")
    if isinstance(outcomes, Mapping):
        for sid, row in outcomes.items():
            if not isinstance(row, Mapping) or (samples := int(row.get("sample_count") or 0)) <= 0:
                continue
            rate = float(row.get("pass_rate") or 0.0)
            _record_sample(
                snap,
                slot_id=str(sid),
                upstream=str(row.get("upstream_model") or ""),
                role_id="",
                skill_id="",
                passed=round(rate * samples),
                weight=samples,
            )
    for prof in feedback.get("skill_lift_profiles") or ():
        if not isinstance(prof, Mapping):
            continue
        samples = max(1, int(prof.get("sample_count") or 1))
        needs_cal = (
            bool(prof.get("needs_skill_calibration"))
            or float(prof.get("rubber_stamp_rate") or 0.0) >= policy.weak_rubber_stamp_floor
            or float(prof.get("false_positive_rate") or 0.0) >= policy.weak_false_positive_floor
        )
        _record_sample(
            snap,
            slot_id=str(prof.get("slot_id") or "").strip(),
            upstream=str(prof.get("upstream_model") or ""),
            role_id="",
            skill_id=str(prof.get("skill_id") or "").strip(),
            passed=round(float(prof.get("balanced_score") or 0.0) * samples),
            needs_calibration=needs_cal,
            weight=samples,
        )
    _finalize_calibration_flags(snap, policy)
    return snap if snap.has_history else None


def load_eval_coverage(  # noqa: PLR0913
    *,
    analytics_db_path: Path | str | None = None,
    trace_log_path: Path | str | None = None,
    routing_feedback: Mapping[str, Any] | None = None,
    routing_feedback_path: Path | str | None = None,
    policy: CoverageTargetingPolicy | None = None,
) -> CoverageSnapshot:
    """Load read-only eval coverage from analytics DB, falling back to traces or feedback."""
    pol = policy or load_coverage_targeting_policy()
    if (db := _resolve_existing_db(analytics_db_path)) is not None and (
        snap := _load_from_analytics_db(db, pol)
    ) is not None:
        return snap
    if (
        trace := _resolve_existing_file(trace_log_path, _TRACE_ENV, _DEFAULT_TRACE_PATH)
    ) is not None and (snap := _load_from_traces(trace, pol)) is not None:
        return snap
    fb: Mapping[str, Any] | None = (
        routing_feedback if isinstance(routing_feedback, Mapping) else None
    )
    if fb is None:
        fb_path = _resolve_existing_file(
            routing_feedback_path, _FEEDBACK_ENV, DEFAULT_ROUTING_FEEDBACK_PATH
        )
        if fb_path is not None:
            fb = load_routing_feedback(fb_path)
    if isinstance(fb, Mapping) and (snap := _load_from_feedback(fb, pol)) is not None:
        return snap
    return CoverageSnapshot(source="empty", has_history=False)


__all__ = ["CellCoverage", "CoverageSnapshot", "load_eval_coverage"]
