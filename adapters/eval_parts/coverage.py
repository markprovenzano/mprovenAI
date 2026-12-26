"""Read-only eval coverage reader over analytics DB, JSONL traces, and routing feedback."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping, Sequence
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

from .coverage_dimensions import (
    ingest_analytics_rows_into_snapshot,
    ingest_feedback_into_snapshot,
    ingest_trace_into_snapshot,
    record_dimension_counts,
)
from .runtime_policy import (
    CoverageTargetingPolicy,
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
    """Read-only snapshot of completed capability samples across all six catalog dimensions."""

    source: str = "empty"
    has_history: bool = False
    model_counts: dict[tuple[str, str], int] = field(default_factory=dict)
    tag_counts: dict[str, int] = field(default_factory=dict)
    role_counts: dict[str, int] = field(default_factory=dict)
    skill_counts: dict[str, int] = field(default_factory=dict)
    tool_counts: dict[str, int] = field(default_factory=dict)
    input_format_counts: dict[str, int] = field(default_factory=dict)
    output_format_counts: dict[str, int] = field(default_factory=dict)
    suite_counts: dict[str, int] = field(default_factory=dict)
    case_counts: dict[str, int] = field(default_factory=dict)
    dimension_stats: dict[tuple[str, str], CellCoverage] = field(default_factory=dict)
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
            return self.tag_counts.get(up_l, 0)
        slot_cov = self.slot_stats.get(sid)
        return slot_cov.samples if slot_cov is not None else 0

    def dimension_sample_count(self, dimension: str, item_id: str) -> int:
        """Return completed sample count for one item in a catalog dimension."""
        clean = item_id.strip()
        if not clean:
            return 0
        dim_map: dict[str, Mapping[str, int]] = {
            "roles": self.role_counts,
            "skills": self.skill_counts,
            "tools": self.tool_counts,
            "input_formats": self.input_format_counts,
            "output_formats": self.output_format_counts,
        }
        return int(dim_map.get(dimension, {}).get(clean, 0))

    def dimension_needs_calibration(
        self, dimension: str, item_id: str, policy: CoverageTargetingPolicy | None = None
    ) -> bool:
        """Return True when recorded samples for ``(dimension, item_id)`` are weak/uncalibrated."""
        pol = policy or load_coverage_targeting_policy()
        cell = self.dimension_stats.get((dimension, item_id.strip()))
        if cell is None or cell.samples <= 0:
            return False
        return bool(cell.needs_calibration or cell.pass_rate < pol.proven_pass_rate_floor)

    def suite_sample_count(self, suite_id: str) -> int:
        """Return completed capability sample count for one benchmark ``suite_id``."""
        return int(self.suite_counts.get(suite_id.strip(), 0)) if suite_id.strip() else 0

    def case_sample_count(self, case_id: str) -> int:
        """Return completed capability sample count for one benchmark ``case_id``."""
        return int(self.case_counts.get(case_id.strip(), 0)) if case_id.strip() else 0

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


def _bump_cell(  # noqa: PLR0913
    cell: CellCoverage,
    *,
    passed: int,
    weight: int,
    rubber_stamped: bool,
    false_positive: bool,
    needs_calibration: bool,
) -> None:
    cell.samples += weight
    cell.passed += passed
    if rubber_stamped:
        cell.rubber_stamps += weight
    if false_positive:
        cell.false_positives += weight
    if needs_calibration:
        cell.needs_calibration = True


def _record_sample(  # noqa: PLR0913
    snap: CoverageSnapshot,
    *,
    slot_id: str,
    upstream: str,
    role_id: str,
    skill_id: str,
    skill_ids: Sequence[str] = (),
    tool_ids: Sequence[str] = (),
    input_format_id: str = "",
    output_format_id: str = "",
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
    all_skills = list(dict.fromkeys([s.strip() for s in (skill_id, *skill_ids) if s.strip()]))
    primary_skill = all_skills[0] if all_skills else ""
    for target_map, key in (
        (snap.cell_stats, (sid, up_l, role_id.strip(), primary_skill)),
        (snap.cell_stats, (sid, up_l, "", "")),
        (snap.slot_stats, sid),
    ):
        _bump_cell(
            target_map.setdefault(key, CellCoverage()),  # type: ignore[arg-type]
            passed=passed,
            weight=weight,
            rubber_stamped=rubber_stamped,
            false_positive=false_positive,
            needs_calibration=needs_calibration,
        )
    record_dimension_counts(
        snap,
        role_id=role_id.strip(),
        skill_ids=all_skills,
        tool_ids=[t.strip() for t in tool_ids if t.strip()],
        input_format_id=input_format_id.strip(),
        output_format_id=output_format_id.strip(),
        passed=passed,
        weight=weight,
        rubber_stamped=rubber_stamped,
        false_positive=false_positive,
        needs_calibration=needs_calibration,
        cell_factory=CellCoverage,
        bump_fn=_bump_cell,
    )


def _finalize_calibration_flags(snap: CoverageSnapshot, policy: CoverageTargetingPolicy) -> None:
    for cell in (
        *snap.cell_stats.values(),
        *snap.slot_stats.values(),
        *snap.dimension_stats.values(),
    ):
        if cell.samples <= 0:
            continue
        if (
            cell.rubber_stamp_rate >= policy.weak_rubber_stamp_floor
            or cell.false_positive_rate >= policy.weak_false_positive_floor
        ):
            cell.needs_calibration = True


def _resolve_existing_db(explicit: Path | str | None) -> Path | None:
    if explicit is not None:
        return Path(explicit) if Path(explicit).is_file() else None
    if env := os.environ.get(ANALYTICS_DB_PATH_ENV, "").strip():
        return Path(env) if Path(env).is_file() else None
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
        ingest_analytics_rows_into_snapshot(
            snap, conn, parse_json_fn=parse_json_mapping, record_fn=_record_sample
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
        return Path(explicit) if Path(explicit).is_file() else None
    if env := os.environ.get(env_key, "").strip():
        return Path(env) if Path(env).is_file() else None
    if "unittest" in sys.modules:
        return None
    return default_path if default_path.is_file() else None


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
            ingest_trace_into_snapshot(
                snap,
                rec,
                classify_infra_fn=classify_infra_fault,
                canary_passed_fn=canary_passed_flag,
                record_fn=_record_sample,
            )
    _finalize_calibration_flags(snap, policy)
    return snap if snap.has_history else None


def _load_from_feedback(
    feedback: Mapping[str, Any], policy: CoverageTargetingPolicy
) -> CoverageSnapshot | None:
    snap = CoverageSnapshot(source="routing_feedback")
    ingest_feedback_into_snapshot(snap, feedback, policy, _record_sample)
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
