"""Per-case skill-lift paired outcome flips and cross-model regression aggregation."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

HURT_FLIP_CLASSES: frozenset[str] = frozenset({"hurt_false_positive", "hurt_missed_defect"})


def classify_pair_flip(*, canary_label: str, base_passed: bool, skill_passed: bool) -> str:
    """Classify one matched ``(baseline, skill_assisted)`` outcome transition."""
    label = canary_label.strip().lower()
    if base_passed and skill_passed:
        return "unchanged_pass"
    if not base_passed and not skill_passed:
        return "unchanged_fail"
    if not base_passed and skill_passed:
        return "helped_catch_defect" if label == "poisoned" else "helped_avoid_fp"
    return "hurt_missed_defect" if label == "poisoned" else "hurt_false_positive"


def _run_tokens(run: Mapping[str, Any]) -> int:
    return int(run.get("input_tokens") or 0) + int(run.get("output_tokens") or 0)


def _run_canary_passed(run: Mapping[str, Any]) -> bool:
    grade = run.get("canary_grade")
    if isinstance(grade, Mapping) and "passed" in grade:
        return bool(grade["passed"])
    return bool(run.get("benchmark_passed", False))


def _canonical_skill_id(assisted_skills: Sequence[str]) -> tuple[str, list[str]]:
    clean = [str(s).strip() for s in assisted_skills if str(s).strip()]
    if not clean:
        return "unspecified", []
    return "+".join(clean), clean


def build_pair_case_flips(  # noqa: PLR0913, PLR0917
    slot_id: str,
    role_id: str,
    assisted_skills: Sequence[str],
    matched_keys: Sequence[str],
    base_idx: Mapping[str, Mapping[str, Any]],
    assist_idx: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Emit per-``(slot_id, skill_id, canary_base_id)`` paired outcome flip records."""
    skill_key, skill_list = _canonical_skill_id(assisted_skills)
    flips: list[dict[str, Any]] = []
    for base_id in matched_keys:
        base_run = base_idx[base_id]
        assist_run = assist_idx[base_id]
        label = str(assist_run.get("canary_label") or base_run.get("canary_label") or "clean")
        base_passed = _run_canary_passed(base_run)
        skill_passed = _run_canary_passed(assist_run)
        lat_delta = int(assist_run.get("latency_ms") or 0) - int(base_run.get("latency_ms") or 0)
        tok_delta = _run_tokens(assist_run) - _run_tokens(base_run)
        flips.append(
            {
                "slot_id": slot_id,
                "role_id": role_id,
                "skill_id": skill_key,
                "skill_ids": skill_list,
                "canary_base_id": base_id,
                "canary_label": label.strip().lower(),
                "base_passed": base_passed,
                "skill_passed": skill_passed,
                "flip_class": classify_pair_flip(
                    canary_label=label, base_passed=base_passed, skill_passed=skill_passed
                ),
                "latency_delta_ms": lat_delta,
                "token_delta": tok_delta,
            }
        )
    return flips


def aggregate_case_regressions(case_flips: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate cross-model per-case regression counts sorted by highest regression count."""
    slots_by_key: dict[tuple[str, str], set[str]] = defaultdict(set)
    counts_by_key: dict[tuple[str, str], int] = defaultdict(int)
    for row in case_flips:
        flip = str(row.get("flip_class") or "").strip()
        base_id = str(row.get("canary_base_id") or "").strip()
        slot_id = str(row.get("slot_id") or "").strip()
        if flip not in HURT_FLIP_CLASSES or not base_id:
            continue
        key = (base_id, flip)
        counts_by_key[key] += 1
        if slot_id:
            slots_by_key[key].add(slot_id)
    summary: list[dict[str, Any]] = [
        {
            "canary_base_id": base_id,
            "flip_class": flip,
            "count": count,
            "slots": sorted(slots_by_key[(base_id, flip)]),
        }
        for (base_id, flip), count in counts_by_key.items()
    ]
    summary.sort(key=lambda item: (-int(item["count"]), item["canary_base_id"], item["flip_class"]))
    return summary


def format_top_case_regressions_line(
    case_regressions: Sequence[Mapping[str, Any]] | None,
    *,
    max_items: int = 5,
) -> str | None:
    """Render one compact cross-model per-case skill-lift regression diagnostic line."""
    if not isinstance(case_regressions, Sequence) or isinstance(case_regressions, str | bytes):
        return None
    parts = [
        f"{row['canary_base_id']} ({row['flip_class']}={int(row['count'])})"
        for row in case_regressions[: max(1, int(max_items))]
        if isinstance(row, Mapping)
        and str(row.get("canary_base_id") or "").strip()
        and str(row.get("flip_class") or "").strip()
        and int(row.get("count") or 0) > 0
    ]
    if not parts:
        return None
    return f"Top skill-lift regressions by case: {', '.join(parts)}"


def build_skill_lift_profile_row(
    key: tuple[str, str, tuple[str, ...], str, str, str],
    rates: Mapping[str, Any],
    ps: Mapping[str, Any],
) -> dict[str, Any]:
    """Assemble one per-(slot, role, skills, io_format, mode) skill-lift profile record."""
    slot, role, skills, in_fmt, out_fmt, mode = key
    b_status = str(ps.get("binding_status") or "incomplete_pairs")
    return {
        "slot_id": slot,
        "role_id": role,
        "skill_ids": list(skills),
        "input_format_id": in_fmt,
        "output_format_id": out_fmt,
        "canary_mode": mode,
        "binding_status": b_status,
        "recommended_with_skills": b_status == "recommended_with_skills",
        "needs_skill_calibration": b_status == "needs_skill_calibration",
        "matched_pair_count": int(ps.get("matched_pair_count") or 0),
        "matched_case_ids": list(ps.get("matched_case_ids") or ()),
        "incomplete_pair_rate": float(ps.get("incomplete_pair_rate") or 0.0),
        "skill_lift_delta": float(ps.get("skill_lift_delta") or 0.0),
        "latency_delta_ms": ps.get("latency_delta_ms"),
        "token_delta": ps.get("token_delta"),
        **rates,
    }


def group_canary_runs(
    canary_runs: Sequence[Mapping[str, Any]],
    *,
    default_role_id: str,
    default_input_format: str,
    default_output_format: str,
) -> tuple[
    dict[tuple[str, str, tuple[str, ...], str, str, str], list[Mapping[str, Any]]],
    dict[tuple[str, str, str, str], dict[str, list[Mapping[str, Any]]]],
]:
    """Group graded reviewer canary runs by full profile tuple and matched pair key."""
    by_tuple: dict[tuple[str, str, tuple[str, ...], str, str, str], list[Mapping[str, Any]]] = (
        defaultdict(list)
    )
    by_pair: dict[tuple[str, str, str, str], dict[str, list[Mapping[str, Any]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for run in canary_runs:
        slot = str(run.get("slot_id") or "unknown")
        role = str(run.get("role_id") or default_role_id)
        skills = tuple(str(s) for s in (run.get("skill_ids") or ()) if str(s).strip())
        in_fmt = str(run.get("input_format_id") or default_input_format)
        out_fmt = str(run.get("output_format_id") or default_output_format)
        mode = str(run.get("canary_mode") or "baseline")
        by_tuple[(slot, role, skills, in_fmt, out_fmt, mode)].append(run)
        by_pair[(slot, role, in_fmt, out_fmt)][mode].append(run)
    return by_tuple, by_pair


__all__ = [
    "HURT_FLIP_CLASSES",
    "aggregate_case_regressions",
    "build_pair_case_flips",
    "build_skill_lift_profile_row",
    "classify_pair_flip",
    "format_top_case_regressions_line",
    "group_canary_runs",
]
