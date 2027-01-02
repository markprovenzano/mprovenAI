"""Reviewer canary grading and matched-pair RL/ML skill-lift telemetry aggregation."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from adapters.eval_parts.canary_cases import (
    CANARY_SKILL_IDS,
    DEFAULT_CANARY_INPUT_FORMAT,
    DEFAULT_CANARY_OUTPUT_FORMAT,
    DEFAULT_CANARY_ROLE_ID,
    build_reviewer_canary_cases,
)
from adapters.eval_parts.skill_lift_flips import (
    aggregate_case_regressions,
    build_pair_case_flips,
    build_skill_lift_profile_row,
    classify_pair_flip,
    group_canary_runs,
)
from adapters.eval_parts.skill_lift_report import (
    MAX_ACCEPTABLE_FP_RATE,
    RELIABLE_CATCH_FLOOR,
    balanced_canary_score,
    build_skill_binding_rec,
    canary_taxonomy,
    compute_matched_pair_deltas,
)
from adapters.model_check_parts.skill_injection import (
    ADVERSARIAL_DEFECT_SPECIALIST,
    parse_specialist_verdict,
)
from adapters.model_check_parts.verdict import extract_structured_verdict_json

_INCOMPLETE_REASONS: frozenset[str] = frozenset(
    {
        "provider_timeout",
        "model_unavailable",
        "endpoint_unreachable",
        "rate_limit_exceeded",
        "billing_required",
        "retry_cap_reached",
        "budget_cap_reached",
    }
)
_CANARY_REWRITE_REASONS = frozenset(
    {
        None,
        "",
        "blocked",
        "gate_rejected",
        "disagreement_flagged",
        "audit_verdict_invalid",
    }
)


def _parse_canary_verdict(mode: str, response_text: str) -> tuple[str, bool]:
    parsed = extract_structured_verdict_json(response_text)
    if mode == "skill_assisted":
        evaluated = parse_specialist_verdict(parsed, ADVERSARIAL_DEFECT_SPECIALIST)
        return str(evaluated["verdict"]), bool(evaluated["bare_approval_rejected"])
    observed = (
        str(parsed.get("verdict") or "").strip().lower() or "unparsed"
        if isinstance(parsed, Mapping)
        else "unparsed"
    )
    return observed, False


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
        "defect_taxonomy": canary_taxonomy(
            rubber_stamped=rubber_stamped,
            false_positive=false_positive,
            observed=observed,
            bare_rejected=bare_rejected,
        ),
    }


def extract_base_case_id(run: Mapping[str, Any]) -> str | None:
    """Return canonical canary case identifier shared across baseline and skill_assisted modes."""
    raw_base = str(run.get("canary_base_id") or "").strip()
    if raw_base:
        return raw_base
    cid = str(run.get("case_id") or "").strip()
    for prefix in ("canary:baseline:", "canary:skill_assisted:"):
        if cid.startswith(prefix):
            return cid[len(prefix) :].strip() or None
    return cid or None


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
    metric["canary_base_id"] = str(case.get("canary_base_id") or extract_base_case_id(case) or "")
    metric["role_id"] = str(case.get("role_id") or DEFAULT_CANARY_ROLE_ID)
    metric["skill_ids"] = list(case.get("skill_ids") or ())
    metric["input_format_id"] = str(case.get("input_format_id") or DEFAULT_CANARY_INPUT_FORMAT)
    metric["output_format_id"] = str(case.get("output_format_id") or DEFAULT_CANARY_OUTPUT_FORMAT)
    if report.get("deterministic_canary_graded"):
        metric["deterministic_canary_graded"] = True
        metric["verdict_valid"] = bool(
            report.get("canary_verdict_valid", grade["observed_verdict"] != "unparsed")
        )
        metric["checker_slot_id"] = "deterministic_canary_grader"
        if grade["passed"] and metric.get("failure_reason") == "audit_verdict_invalid":
            metric["failure_reason"] = None
    if not grade["passed"] and metric.get("failure_reason") in _CANARY_REWRITE_REASONS:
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
    tax: Counter[str] = Counter(
        str(tag)
        for run in items
        if isinstance(grade := run.get("canary_grade"), Mapping)
        for tag in (grade.get("defect_taxonomy") or ())
    )
    return dict(sorted(tax.items()))


def _canary_rates(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    poisoned = [r for r in items if r.get("canary_label") == "poisoned"]
    clean = [r for r in items if r.get("canary_label") == "clean"]
    caught = _count_canary_flag(poisoned, "defect_caught")
    stamped = _count_canary_flag(poisoned, "rubber_stamped")
    fp = _count_canary_flag(clean, "false_positive")
    recall = caught / len(poisoned) if poisoned else 0.0
    fp_rate = fp / len(clean) if clean else 0.0
    precision = caught / (caught + fp) if (caught + fp) > 0 else 0.0
    f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    return {
        "sample_count": len(items),
        "poisoned_count": len(poisoned),
        "clean_count": len(clean),
        "defect_catch_rate": round(recall, 4),
        "recall": round(recall, 4),
        "precision": round(precision, 4),
        "f1_score": round(f1, 4),
        "balanced_score": balanced_canary_score(recall, fp_rate, len(poisoned), len(clean)),
        "rubber_stamp_rate": round(stamped / len(poisoned), 4) if poisoned else 0.0,
        "false_positive_rate": round(fp_rate, 4),
        "failure_taxonomy": _collect_canary_taxonomy(items),
    }


def is_completed_canary_run(run: Mapping[str, Any]) -> bool:
    """Return True when a canary run completed without transport, timeout, or halt failure."""
    if not isinstance(run.get("canary_grade"), Mapping):
        return False
    flags = ("job_timed_out", "rate_limited", "billing_required", "dead_model", "transient_error")
    if any(bool(run.get(flag)) for flag in flags):
        return False
    return str(run.get("failure_reason") or "").strip() not in _INCOMPLETE_REASONS


def _index_mode_runs(items: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    indexed: dict[str, Mapping[str, Any]] = {}
    label_ordinals: Counter[str] = Counter()
    for run in items:
        key = extract_base_case_id(run)
        if not key:
            lbl = str(run.get("canary_label") or "clean")
            label_ordinals[lbl] += 1
            key = f"{lbl}#{label_ordinals[lbl]}"
        if key not in indexed or (
            not is_completed_canary_run(indexed[key]) and is_completed_canary_run(run)
        ):
            indexed[key] = run
    return indexed


def _compute_matched_pair_stats(
    mode_map: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, Any]:
    """Match completed ``(slot, case_id)`` pairs across baseline and skill_assisted modes."""
    base_idx = _index_mode_runs(mode_map.get("baseline", ()))
    assist_idx = _index_mode_runs(mode_map.get("skill_assisted", ()))
    all_keys = sorted(set(base_idx) | set(assist_idx))
    matched_keys = [
        k
        for k in all_keys
        if k in base_idx
        and k in assist_idx
        and is_completed_canary_run(base_idx[k])
        and is_completed_canary_run(assist_idx[k])
    ]
    total_pairs, matched_count = len(all_keys), len(matched_keys)
    inc_rate = round((total_pairs - matched_count) / total_pairs, 4) if total_pairs > 0 else 0.0
    lat_delta, tok_delta = compute_matched_pair_deltas(matched_keys, base_idx, assist_idx)
    return {
        "total_pair_count": total_pairs,
        "matched_pair_count": matched_count,
        "matched_case_ids": matched_keys,
        "incomplete_pair_rate": inc_rate,
        "matched_base_rates": _canary_rates([base_idx[k] for k in matched_keys])
        if matched_keys
        else None,
        "matched_assist_rates": _canary_rates([assist_idx[k] for k in matched_keys])
        if matched_keys
        else None,
        "all_base_rates": _canary_rates(mode_map["baseline"]) if mode_map.get("baseline") else None,
        "all_assist_rates": (
            _canary_rates(mode_map["skill_assisted"]) if mode_map.get("skill_assisted") else None
        ),
        "latency_delta_ms": lat_delta,
        "token_delta": tok_delta,
        "_base_idx": base_idx,
        "_assist_idx": assist_idx,
    }


def summarize_skill_lift_telemetry(
    runs: Sequence[Mapping[str, Any]],
    *,
    panel_provider_diversity: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute matched-pair per-(slot, role, skills, io_format) canary and skill-lift telemetry."""
    canary_runs = [r for r in runs if isinstance(r.get("canary_grade"), Mapping)]
    if not canary_runs:
        return {
            "profiles": [],
            "recommended_skill_bindings": [],
            "case_flips": [],
            "case_regression_summary": [],
        }
    by_tuple, by_pair = group_canary_runs(
        canary_runs,
        default_role_id=DEFAULT_CANARY_ROLE_ID,
        default_input_format=DEFAULT_CANARY_INPUT_FORMAT,
        default_output_format=DEFAULT_CANARY_OUTPUT_FORMAT,
    )
    pair_summary_by_key: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    bindings: list[dict[str, Any]] = []
    case_flips: list[dict[str, Any]] = []
    for pair_key, mode_map in sorted(by_pair.items()):
        slot, role, _in_fmt, _out_fmt = pair_key
        pstats = _compute_matched_pair_stats(mode_map)
        assist_skills = (
            list(mode_map["skill_assisted"][0].get("skill_ids") or CANARY_SKILL_IDS)
            if mode_map.get("skill_assisted")
            else list(CANARY_SKILL_IDS)
        )
        case_flips.extend(
            build_pair_case_flips(
                slot,
                role,
                assist_skills,
                pstats["matched_case_ids"],
                pstats["_base_idx"],
                pstats["_assist_idx"],
            )
        )
        rec = build_skill_binding_rec(slot, role, pstats, assist_skills)
        pair_summary_by_key[pair_key] = {
            **pstats,
            "skill_lift_delta": rec["skill_lift_delta"],
            "binding_status": rec["binding_status"],
        }
        bindings.append(rec)
    profiles = [
        build_skill_lift_profile_row(
            key, _canary_rates(items), pair_summary_by_key.get((key[0], key[1], key[3], key[4]), {})
        )
        for key, items in sorted(by_tuple.items())
    ]
    result: dict[str, Any] = {
        "profiles": profiles,
        "recommended_skill_bindings": bindings,
        "case_flips": case_flips,
        "case_regression_summary": aggregate_case_regressions(case_flips),
    }
    if isinstance(panel_provider_diversity, Mapping):
        result["panel_provider_diversity"] = dict(panel_provider_diversity)
    return result


__all__ = [
    "CANARY_SKILL_IDS",
    "DEFAULT_CANARY_INPUT_FORMAT",
    "DEFAULT_CANARY_OUTPUT_FORMAT",
    "DEFAULT_CANARY_ROLE_ID",
    "MAX_ACCEPTABLE_FP_RATE",
    "RELIABLE_CATCH_FLOOR",
    "aggregate_case_regressions",
    "attach_reviewer_canary_grade",
    "build_pair_case_flips",
    "build_reviewer_canary_cases",
    "classify_pair_flip",
    "extract_base_case_id",
    "grade_reviewer_canary_response",
    "is_completed_canary_run",
    "summarize_skill_lift_telemetry",
]
