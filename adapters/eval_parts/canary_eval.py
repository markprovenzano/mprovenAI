"""Reviewer canary grading and matched-pair RL/ML skill-lift telemetry aggregation."""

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
from adapters.eval_parts.skill_lift_report import (
    MAX_ACCEPTABLE_FP_RATE,
    RELIABLE_CATCH_FLOOR,
    build_skill_binding_rec,
    compute_matched_pair_deltas,
)
from adapters.model_check_parts.verdict import extract_structured_verdict_json
from adapters.triage_parts.micro_reviewers import (
    ADVERSARIAL_DEFECT_SPECIALIST,
    parse_specialist_verdict,
)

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
    {None, "", "blocked", "gate_rejected", "disagreement_flagged", "audit_verdict_invalid"}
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


def _balanced_score(recall: float, fp_rate: float, poisoned_n: int, clean_n: int) -> float:
    specificity = 1.0 - fp_rate
    if poisoned_n and clean_n:
        return round((recall + specificity) / 2.0, 4)
    return round(recall, 4) if poisoned_n else (round(specificity, 4) if clean_n else 0.0)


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
        "balanced_score": _balanced_score(recall, fp_rate, len(poisoned), len(clean)),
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


def summarize_skill_lift_telemetry(
    runs: Sequence[Mapping[str, Any]],
    *,
    panel_provider_diversity: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute matched-pair per-(slot, role, skills, io_format) canary and skill-lift telemetry."""
    canary_runs = [r for r in runs if isinstance(r.get("canary_grade"), Mapping)]
    if not canary_runs:
        return {"profiles": [], "recommended_skill_bindings": []}
    by_tuple, by_pair = _group_canary_runs(canary_runs)
    pair_summary_by_key: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    bindings: list[dict[str, Any]] = []
    for pair_key, mode_map in sorted(by_pair.items()):
        slot, role, _in_fmt, _out_fmt = pair_key
        pstats = _compute_matched_pair_stats(mode_map)
        assist_skills = (
            list(mode_map["skill_assisted"][0].get("skill_ids") or CANARY_SKILL_IDS)
            if mode_map.get("skill_assisted")
            else list(CANARY_SKILL_IDS)
        )
        rec = build_skill_binding_rec(slot, role, pstats, assist_skills)
        pair_summary_by_key[pair_key] = {**pstats, "skill_lift_delta": rec["skill_lift_delta"]}
        bindings.append(rec)
    profiles = []
    for (slot, role, skills, in_fmt, out_fmt, mode), items in sorted(by_tuple.items()):
        ps = pair_summary_by_key.get((slot, role, in_fmt, out_fmt), {})
        profiles.append(
            {
                "slot_id": slot,
                "role_id": role,
                "skill_ids": list(skills),
                "input_format_id": in_fmt,
                "output_format_id": out_fmt,
                "canary_mode": mode,
                "matched_pair_count": int(ps.get("matched_pair_count") or 0),
                "matched_case_ids": list(ps.get("matched_case_ids") or ()),
                "incomplete_pair_rate": float(ps.get("incomplete_pair_rate") or 0.0),
                "skill_lift_delta": float(ps.get("skill_lift_delta") or 0.0),
                "latency_delta_ms": ps.get("latency_delta_ms"),
                "token_delta": ps.get("token_delta"),
                **_canary_rates(items),
            }
        )
    result: dict[str, Any] = {"profiles": profiles, "recommended_skill_bindings": bindings}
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
    "attach_reviewer_canary_grade",
    "build_reviewer_canary_cases",
    "extract_base_case_id",
    "grade_reviewer_canary_response",
    "is_completed_canary_run",
    "summarize_skill_lift_telemetry",
]
