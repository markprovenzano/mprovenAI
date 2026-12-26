"""Multi-dimension catalog coverage extraction across models, roles, skills, tools, and formats."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .runtime_policy import extract_role_and_skill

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


__all__ = [
    "VALID_COVERAGE_DIMENSIONS",
    "extract_all_dimensions",
    "ingest_analytics_rows_into_snapshot",
    "ingest_feedback_into_snapshot",
    "ingest_trace_into_snapshot",
    "load_analytics_tool_counts",
    "query_analytics_trial_rows",
    "record_dimension_counts",
]
