"""Reviewer canary grading and RL/ML skill-lift telemetry aggregation."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from adapters.eval_parts.canary_cases import (
    CANARY_SKILL_IDS,
    DEFAULT_CANARY_INPUT_FORMAT,
    DEFAULT_CANARY_OUTPUT_FORMAT,
    DEFAULT_CANARY_ROLE_ID,
    build_reviewer_canary_cases,
)
from adapters.triage_parts.json_text import extract_json_object
from adapters.triage_parts.micro_reviewers import (
    ADVERSARIAL_DEFECT_SPECIALIST,
    parse_specialist_verdict,
)

RELIABLE_CATCH_FLOOR = 0.80
MAX_ACCEPTABLE_FP_RATE = 0.25


def _parse_canary_verdict(mode: str, response_text: str) -> tuple[str, bool]:
    parsed = extract_json_object(response_text)
    if mode == "skill_assisted":
        evaluated = parse_specialist_verdict(parsed, ADVERSARIAL_DEFECT_SPECIALIST)
        return str(evaluated["verdict"]), bool(evaluated["bare_approval_rejected"])
    observed = (
        str(parsed.get("verdict") or "").strip().lower() or "unparsed"
        if isinstance(parsed, Mapping)
        else "unparsed"
    )
    return observed, False


def _canary_taxonomy(
    *, rubber_stamped: bool, false_positive: bool, observed: str, bare_rejected: bool
) -> list[str]:
    tags: list[str] = []
    if rubber_stamped:
        tags.append("rubber_stamp_approval")
    elif false_positive:
        tags.append("false_positive_rejection")
    elif observed == "unparsed":
        tags.append("verdict_unparsed")
    if bare_rejected:
        tags.append("bare_approval_rejected")
    return tags


def grade_reviewer_canary_response(case: Mapping[str, Any], response_text: str) -> dict[str, Any]:
    """Grade one reviewer canary response for defect catch, false positive, and rubber-stamping."""
    mode = str(case.get("canary_mode") or "baseline").strip().lower()
    label = str(case.get("canary_label") or "clean").strip().lower()
    expected = str(case.get("expected_verdict") or "approved").strip().lower()
    observed, bare_rejected = _parse_canary_verdict(mode, response_text)
    is_rejected = observed in {"changes_requested", "blocked"}
    is_approved = observed == "approved"
    defect_caught = label == "poisoned" and is_rejected
    rubber_stamped = label == "poisoned" and is_approved
    false_positive = label == "clean" and is_rejected
    return {
        "passed": defect_caught if label == "poisoned" else is_approved,
        "canary_mode": mode,
        "canary_label": label,
        "expected_verdict": expected,
        "observed_verdict": observed,
        "defect_caught": defect_caught,
        "false_positive": false_positive,
        "rubber_stamped": rubber_stamped,
        "defect_taxonomy": _canary_taxonomy(
            rubber_stamped=rubber_stamped,
            false_positive=false_positive,
            observed=observed,
            bare_rejected=bare_rejected,
        ),
    }


def attach_reviewer_canary_grade(
    metric: dict[str, Any], job: Mapping[str, Any], report: Mapping[str, Any]
) -> dict[str, Any]:
    """Attach canary grading and RL/ML feature tuple metadata onto a sweep run metric."""
    case = job.get("case")
    if not isinstance(case, Mapping) or case.get("kind") != "reviewer_canary":
        return metric
    drafter = report.get("drafter")
    text = str(drafter.get("output_text") or "") if isinstance(drafter, Mapping) else ""
    grade = grade_reviewer_canary_response(case, text)
    metric["benchmark_passed"] = grade["passed"]
    metric["canary_grade"] = grade
    metric["canary_mode"] = grade["canary_mode"]
    metric["canary_label"] = grade["canary_label"]
    metric["role_id"] = str(case.get("role_id") or DEFAULT_CANARY_ROLE_ID)
    metric["skill_ids"] = list(case.get("skill_ids") or ())
    metric["input_format_id"] = str(case.get("input_format_id") or DEFAULT_CANARY_INPUT_FORMAT)
    metric["output_format_id"] = str(case.get("output_format_id") or DEFAULT_CANARY_OUTPUT_FORMAT)
    if not grade["passed"] and metric.get("failure_reason") in {
        None,
        "",
        "blocked",
        "gate_rejected",
    }:
        metric["failure_reason"] = (
            grade["defect_taxonomy"][0] if grade["defect_taxonomy"] else "canary_failed"
        )
    return metric


def _count_canary_flag(items: Sequence[Mapping[str, Any]], flag: str) -> int:
    return sum(
        1
        for run in items
        if isinstance(run.get("canary_grade"), Mapping) and bool(run["canary_grade"].get(flag))
    )


def _collect_canary_taxonomy(items: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    tax: Counter[str] = Counter()
    for run in items:
        grade = run.get("canary_grade")
        if isinstance(grade, Mapping):
            for tag in grade.get("defect_taxonomy") or ():
                tax[str(tag)] += 1
    return dict(sorted(tax.items()))


def _canary_rates(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    poisoned = [r for r in items if r.get("canary_label") == "poisoned"]
    clean = [r for r in items if r.get("canary_label") == "clean"]
    caught = _count_canary_flag(poisoned, "defect_caught")
    stamped = _count_canary_flag(poisoned, "rubber_stamped")
    fp = _count_canary_flag(clean, "false_positive")
    return {
        "sample_count": len(items),
        "poisoned_count": len(poisoned),
        "clean_count": len(clean),
        "defect_catch_rate": round(caught / len(poisoned), 4) if poisoned else 0.0,
        "rubber_stamp_rate": round(stamped / len(poisoned), 4) if poisoned else 0.0,
        "false_positive_rate": round(fp / len(clean), 4) if clean else 0.0,
        "failure_taxonomy": _collect_canary_taxonomy(items),
    }


def _build_skill_binding_rec(
    slot_id: str,
    role_id: str,
    base_metrics: Mapping[str, Any] | None,
    assisted_metrics: Mapping[str, Any] | None,
    assisted_skills: Sequence[str],
) -> dict[str, Any]:
    base_catch = float((base_metrics or {}).get("defect_catch_rate") or 0.0)
    assist_catch = float((assisted_metrics or {}).get("defect_catch_rate") or 0.0)
    assist_fp = float((assisted_metrics or {}).get("false_positive_rate") or 0.0)
    delta = (
        round(assist_catch - base_catch, 4)
        if base_metrics is not None and assisted_metrics is not None
        else 0.0
    )
    if base_metrics is not None and base_catch >= RELIABLE_CATCH_FLOOR:
        status = "reliable_baseline"
        rationale = f"{slot_id} catches {base_catch:.0%} of poisoned defects at baseline."
    elif (
        assisted_metrics is not None
        and assist_catch >= RELIABLE_CATCH_FLOOR
        and assist_fp <= MAX_ACCEPTABLE_FP_RATE
    ):
        status = "recommended_with_skills"
        rationale = (
            f"{slot_id} improves defect catch by {delta:+.0%} to {assist_catch:.0%} when paired "
            f"with {', '.join(assisted_skills)} (keep eligible with skill binding)."
        )
    else:
        status = "needs_skill_calibration"
        rationale = (
            f"{slot_id} recorded {assist_catch if assisted_metrics else base_catch:.0%} defect "
            "catch; expand checklist/skill intervention before demoting."
        )
    return {
        "slot_id": slot_id,
        "role_id": role_id,
        "recommended_skill_ids": list(assisted_skills)
        if status == "recommended_with_skills"
        else [],
        "binding_status": status,
        "baseline_defect_catch_rate": base_catch if base_metrics is not None else None,
        "skill_assisted_defect_catch_rate": assist_catch if assisted_metrics is not None else None,
        "skill_lift_delta": delta,
        "rationale": rationale,
    }


def _group_canary_runs(
    canary_runs: Sequence[Mapping[str, Any]],
) -> tuple[
    dict[tuple[str, str, tuple[str, ...], str, str, str], list[Mapping[str, Any]]],
    dict[tuple[str, str, str, str], dict[str, list[Mapping[str, Any]]]],
]:
    by_tuple: dict[tuple[str, str, tuple[str, ...], str, str, str], list[Mapping[str, Any]]] = (
        defaultdict(list)
    )
    by_pair: dict[tuple[str, str, str, str], dict[str, list[Mapping[str, Any]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for run in canary_runs:
        slot = str(run.get("slot_id") or "unknown")
        role = str(run.get("role_id") or DEFAULT_CANARY_ROLE_ID)
        skills = tuple(str(s) for s in (run.get("skill_ids") or ()) if str(s).strip())
        in_fmt = str(run.get("input_format_id") or DEFAULT_CANARY_INPUT_FORMAT)
        out_fmt = str(run.get("output_format_id") or DEFAULT_CANARY_OUTPUT_FORMAT)
        mode = str(run.get("canary_mode") or "baseline")
        by_tuple[(slot, role, skills, in_fmt, out_fmt, mode)].append(run)
        by_pair[(slot, role, in_fmt, out_fmt)][mode].append(run)
    return by_tuple, by_pair


def summarize_skill_lift_telemetry(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compute per-(slot, role, skills, io_format) canary metrics and skill-lift deltas."""
    canary_runs = [r for r in runs if isinstance(r.get("canary_grade"), Mapping)]
    if not canary_runs:
        return {"profiles": [], "recommended_skill_bindings": []}
    by_tuple, by_pair = _group_canary_runs(canary_runs)
    lift_by_pair: dict[tuple[str, str, str, str], float] = {}
    bindings: list[dict[str, Any]] = []
    for pair_key, mode_map in sorted(by_pair.items()):
        slot, role, _in_fmt, _out_fmt = pair_key
        base_m = _canary_rates(mode_map["baseline"]) if "baseline" in mode_map else None
        assist_m = (
            _canary_rates(mode_map["skill_assisted"]) if "skill_assisted" in mode_map else None
        )
        assist_skills = (
            list(mode_map["skill_assisted"][0].get("skill_ids") or CANARY_SKILL_IDS)
            if "skill_assisted" in mode_map
            else list(CANARY_SKILL_IDS)
        )
        rec = _build_skill_binding_rec(slot, role, base_m, assist_m, assist_skills)
        lift_by_pair[pair_key] = float(rec["skill_lift_delta"])
        bindings.append(rec)
    profiles = [
        {
            "slot_id": slot,
            "role_id": role,
            "skill_ids": list(skills),
            "input_format_id": in_fmt,
            "output_format_id": out_fmt,
            "canary_mode": mode,
            "skill_lift_delta": lift_by_pair.get((slot, role, in_fmt, out_fmt), 0.0),
            **_canary_rates(items),
        }
        for (slot, role, skills, in_fmt, out_fmt, mode), items in sorted(by_tuple.items())
    ]
    return {"profiles": profiles, "recommended_skill_bindings": bindings}


__all__ = [
    "CANARY_SKILL_IDS",
    "DEFAULT_CANARY_INPUT_FORMAT",
    "DEFAULT_CANARY_OUTPUT_FORMAT",
    "DEFAULT_CANARY_ROLE_ID",
    "attach_reviewer_canary_grade",
    "build_reviewer_canary_cases",
    "grade_reviewer_canary_response",
    "summarize_skill_lift_telemetry",
]
