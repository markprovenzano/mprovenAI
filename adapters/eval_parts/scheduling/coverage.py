"""Read-only eval coverage snapshots and 6D catalog dimension coverage indexing."""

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
from adapters.eval_parts.execution.runtime_policy import (
    CoverageTargetingPolicy,
    extract_role_and_skill,
    load_coverage_targeting_policy,
    parse_json_mapping,
)
from adapters.model_check_parts.routing import (
    DEFAULT_ROUTING_FEEDBACK_PATH,
    load_routing_feedback,
)

VALID_COVERAGE_DIMENSIONS: tuple[str, ...] = (
    "models",
    "roles",
    "skills",
    "tools",
    "input_formats",
    "output_formats",
)

_STAGE_ONLY_NAMES: frozenset[str] = frozenset(
    {
        "load_state",
        "project_context",
        "pre_call_gates",
        "invoke_handler",
        "post_call_gates",
        "commit_state",
        "emit_telemetry",
        "adversarial_review",
        "gate_ratchet_review",
        "human_approval_gate",
        "budget_guardrail_halt",
    }
)


def _clean_str(val: Any) -> str:
    return str(val).strip() if isinstance(val, str) and val.strip() else ""


def _extract_tool_ids(case_id: str, payload: Mapping[str, Any]) -> list[str]:
    tools: list[str] = []
    if (single := _clean_str(payload.get("tool_id"))) and single not in tools:
        tools.append(single)
    if case_id.startswith("tool:") and (cid_tool := case_id[5:].strip()) and cid_tool not in tools:
        tools.append(cid_tool)
    raw_calls = payload.get("tool_calls")
    if isinstance(raw_calls, Sequence) and not isinstance(raw_calls, str | bytes):
        for item in raw_calls:
            tid = (
                _clean_str(item.get("tool_id") or item.get("name"))
                if isinstance(item, Mapping)
                else _clean_str(item)
            )
            if tid and tid not in _STAGE_ONLY_NAMES and tid not in tools:
                tools.append(tid)
    return tools


def extract_all_dimensions(
    case_id: str,
    payload: Mapping[str, Any],
    *,
    explicit_skill: str = "",
    explicit_in_fmt: str = "",
    explicit_out_fmt: str = "",
) -> dict[str, Any]:
    """Extract normalized role, skills, tools, input_format, and output_format IDs."""
    role_id, p_skill = extract_role_and_skill(case_id, payload)
    skills: list[str] = []
    if explicit_skill.strip():
        skills.append(explicit_skill.strip())
    raw_skills = payload.get("skill_ids")
    if isinstance(raw_skills, Sequence) and not isinstance(raw_skills, str | bytes):
        for item in raw_skills:
            if (sid := _clean_str(item)) and sid not in skills:
                skills.append(sid)
    if p_skill and p_skill not in skills:
        skills.append(p_skill)
    in_fmt = explicit_in_fmt.strip() or _clean_str(payload.get("input_format_id"))
    if not in_fmt and case_id.startswith("input_format:"):
        in_fmt = case_id[len("input_format:") :].strip()
    out_fmt = explicit_out_fmt.strip() or _clean_str(payload.get("output_format_id"))
    if not out_fmt and case_id.startswith("output_format:"):
        out_fmt = case_id[len("output_format:") :].strip()
    return {
        "role_id": role_id,
        "skill_ids": skills,
        "tool_ids": _extract_tool_ids(case_id, payload),
        "input_format_id": in_fmt,
        "output_format_id": out_fmt,
    }


def load_analytics_tool_counts(conn: Any) -> dict[str, int]:
    """Query completed capability trial tool counts from ``fact_tool_calls`` read-only."""
    try:
        rows = conn.fetchall(
            "SELECT tc.tool_id, COUNT(DISTINCT tc.trial_sk) FROM fact_tool_calls tc "
            "JOIN fact_trials t ON t.trial_sk = tc.trial_sk "
            "WHERE COALESCE(t.is_capability_trial, 1) = 1 "
            "AND COALESCE(t.excluded_from_capability, 0) = 0 "
            "GROUP BY tc.tool_id"
        )
    except Exception:  # noqa: BLE001
        return {}
    counts: dict[str, int] = {}
    for tool_id, cnt in rows:
        tid = _clean_str(tool_id)
        if tid and tid not in _STAGE_ONLY_NAMES:
            counts[tid] = counts.get(tid, 0) + max(0, int(cnt or 0))
    return counts


def query_analytics_trial_rows(conn: Any) -> list[tuple[Any, ...]]:
    """Query capability trials including format columns, falling back on older DB schemas."""
    with_formats = (
        "SELECT m.slot_id, m.upstream_model, COALESCE(c.case_id, ''), t.passed, "
        "COALESCE(b.skill_id, ''), COALESCE(p.payload_text, ''), "
        "COALESCE(t.input_format_id, ''), COALESCE(t.output_format_id, ''), "
        "COALESCE(c.suite_id, '') FROM fact_trials t "
        "JOIN dim_models m ON m.model_sk = t.model_sk "
        "LEFT JOIN dim_cases c ON c.case_sk = t.case_sk "
        "LEFT JOIN bridge_trial_skills b ON b.trial_sk = t.trial_sk "
        "LEFT JOIN dim_payloads p ON p.payload_sha256 = t.payload_sha256 "
        "WHERE COALESCE(t.is_capability_trial, 1) = 1 "
        "AND COALESCE(t.excluded_from_capability, 0) = 0"
    )
    try:
        return list(conn.fetchall(with_formats))
    except Exception:  # noqa: BLE001
        legacy = (
            "SELECT m.slot_id, m.upstream_model, COALESCE(c.case_id, ''), t.passed, "
            "COALESCE(b.skill_id, ''), COALESCE(p.payload_text, ''), '', '', "
            "COALESCE(c.suite_id, '') FROM fact_trials t "
            "JOIN dim_models m ON m.model_sk = t.model_sk "
            "LEFT JOIN dim_cases c ON c.case_sk = t.case_sk "
            "LEFT JOIN bridge_trial_skills b ON b.trial_sk = t.trial_sk "
            "LEFT JOIN dim_payloads p ON p.payload_sha256 = t.payload_sha256 "
            "WHERE COALESCE(t.is_capability_trial, 1) = 1 "
            "AND COALESCE(t.excluded_from_capability, 0) = 0"
        )
        return list(conn.fetchall(legacy))


def record_dimension_counts(  # noqa: PLR0913
    snap: Any,
    *,
    role_id: str,
    skill_ids: Sequence[str],
    tool_ids: Sequence[str],
    input_format_id: str,
    output_format_id: str,
    passed: int,
    weight: int,
    rubber_stamped: bool,
    false_positive: bool,
    needs_calibration: bool,
    cell_factory: Any,
    bump_fn: Any,
) -> None:
    """Record per-dimension counts and calibration cells across roles, skills, tools, formats."""
    entries: list[tuple[str, dict[str, int], str]] = []
    if role_id:
        entries.append(("roles", snap.role_counts, role_id))
    for sk in skill_ids:
        if sk:
            entries.append(("skills", snap.skill_counts, sk))
    for tid in tool_ids:
        if tid:
            entries.append(("tools", snap.tool_counts, tid))
    if input_format_id:
        entries.append(("input_formats", snap.input_format_counts, input_format_id))
    if output_format_id:
        entries.append(("output_formats", snap.output_format_counts, output_format_id))
    for dim, counts, item_id in entries:
        counts[item_id] = counts.get(item_id, 0) + weight
        bump_fn(
            snap.dimension_stats.setdefault((dim, item_id), cell_factory()),
            passed=passed,
            weight=weight,
            rubber_stamped=rubber_stamped,
            false_positive=false_positive,
            needs_calibration=needs_calibration,
        )


def ingest_feedback_into_snapshot(
    snap: Any, feedback: Mapping[str, Any], policy: Any, record_fn: Any
) -> None:
    """Populate ``snap`` from ``routing_feedback`` slot outcomes and skill-lift profiles."""
    outcomes = feedback.get("slot_outcomes")
    if isinstance(outcomes, Mapping):
        for sid, row in outcomes.items():
            if not isinstance(row, Mapping) or (samples := int(row.get("sample_count") or 0)) <= 0:
                continue
            rate = float(row.get("pass_rate") or 0.0)
            record_fn(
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
        skills = [str(s).strip() for s in (prof.get("skill_ids") or ()) if str(s).strip()]
        single = str(prof.get("skill_id") or "").strip()
        needs_cal = (
            bool(prof.get("needs_skill_calibration"))
            or float(prof.get("rubber_stamp_rate") or 0.0) >= policy.weak_rubber_stamp_floor
            or float(prof.get("false_positive_rate") or 0.0) >= policy.weak_false_positive_floor
        )
        record_fn(
            snap,
            slot_id=str(prof.get("slot_id") or "").strip(),
            upstream=str(prof.get("upstream_model") or ""),
            role_id=str(prof.get("role_id") or "").strip(),
            skill_id=single or (skills[0] if skills else ""),
            skill_ids=skills,
            input_format_id=str(prof.get("input_format_id") or "").strip(),
            output_format_id=str(prof.get("output_format_id") or "").strip(),
            passed=round(float(prof.get("balanced_score") or 0.0) * samples),
            needs_calibration=needs_cal,
            weight=samples,
        )


def ingest_trace_into_snapshot(
    snap: Any,
    rec: Mapping[str, Any],
    *,
    classify_infra_fn: Any,
    canary_passed_fn: Any,
    record_fn: Any,
) -> None:
    """Ingest one redacted trajectory record into ``snap`` across all six catalog dimensions."""
    if classify_infra_fn(rec)[0]:
        return
    raw_vp = rec.get("version_provenance")
    vp: Mapping[str, Any] = raw_vp if isinstance(raw_vp, Mapping) else {}
    sid = str(rec.get("selected_model_id") or rec.get("slot_id") or "").strip()
    up = str(vp.get("upstream_model") or rec.get("upstream_model") or "").strip()
    cid = str(vp.get("case_id") or rec.get("case_id") or "").strip()
    suite_id = str(vp.get("suite_id") or rec.get("suite_id") or "").strip()
    if suite_id:
        snap.suite_counts[suite_id] = snap.suite_counts.get(suite_id, 0) + 1
    if cid:
        snap.case_counts[cid] = snap.case_counts.get(cid, 0) + 1
    dims = extract_all_dimensions(cid, rec)
    canary_ok = canary_passed_fn(rec)
    passed = (
        canary_ok
        if canary_ok is not None
        else (1 if str(rec.get("status") or "") in {"committed", "reviewed", "ok"} else 0)
    )
    lift = rec.get("skill_lift_telemetry")
    lift_map = lift if isinstance(lift, Mapping) else {}
    delta = lift_map.get("skill_lift_delta")
    record_fn(
        snap,
        slot_id=sid,
        upstream=up,
        role_id=dims["role_id"],
        skill_id=dims["skill_ids"][0] if dims["skill_ids"] else "",
        skill_ids=dims["skill_ids"],
        tool_ids=dims["tool_ids"],
        input_format_id=dims["input_format_id"],
        output_format_id=dims["output_format_id"],
        passed=passed,
        rubber_stamped=bool(lift_map.get("rubber_stamped")),
        false_positive=bool(lift_map.get("false_positive")),
        needs_calibration=isinstance(delta, int | float) and float(delta) <= 0.0,
    )


def ingest_analytics_rows_into_snapshot(
    snap: Any, conn: Any, *, parse_json_fn: Any, record_fn: Any
) -> None:
    """Populate ``snap`` from warehouse capability trials and tool-call rows."""
    _base_cols = 8
    for row in query_analytics_trial_rows(conn):
        sid, up, cid, passed, b_skill, raw_payload, in_fmt, out_fmt = row[:_base_cols]
        suite_id = str(row[_base_cols] or "").strip() if len(row) > _base_cols else ""
        if suite_id:
            snap.suite_counts[suite_id] = snap.suite_counts.get(suite_id, 0) + 1
        if clean_cid := str(cid or "").strip():
            snap.case_counts[clean_cid] = snap.case_counts.get(clean_cid, 0) + 1
        payload = parse_json_fn(raw_payload)
        dims = extract_all_dimensions(
            str(cid or ""),
            payload,
            explicit_skill=str(b_skill or ""),
            explicit_in_fmt=str(in_fmt or ""),
            explicit_out_fmt=str(out_fmt or ""),
        )
        lift = payload.get("skill_lift_telemetry")
        lift_map = lift if isinstance(lift, Mapping) else {}
        delta = lift_map.get("skill_lift_delta")
        record_fn(
            snap,
            slot_id=str(sid or ""),
            upstream=str(up or ""),
            role_id=dims["role_id"],
            skill_id=dims["skill_ids"][0] if dims["skill_ids"] else "",
            skill_ids=dims["skill_ids"],
            tool_ids=dims["tool_ids"],
            input_format_id=dims["input_format_id"],
            output_format_id=dims["output_format_id"],
            passed=1 if int(passed or 0) > 0 else 0,
            rubber_stamped=bool(lift_map.get("rubber_stamped")),
            false_positive=bool(lift_map.get("false_positive")),
            needs_calibration=isinstance(delta, int | float) and float(delta) <= 0.0,
        )
    for tid, cnt in load_analytics_tool_counts(conn).items():
        snap.tool_counts[tid] = max(snap.tool_counts.get(tid, 0), cnt)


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


__all__ = [
    "CellCoverage",
    "CoverageSnapshot",
    "VALID_COVERAGE_DIMENSIONS",
    "extract_all_dimensions",
    "ingest_analytics_rows_into_snapshot",
    "ingest_feedback_into_snapshot",
    "ingest_trace_into_snapshot",
    "load_analytics_tool_counts",
    "load_eval_coverage",
    "query_analytics_trial_rows",
    "record_dimension_counts",
]
