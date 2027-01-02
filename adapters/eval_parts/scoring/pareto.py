"""Per-domain capability scores, FinOps Pareto frontier, and multi-judge bias calibration."""

from __future__ import annotations

import statistics
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from adapters.eval_parts.execution.runtime_policy import (
    EvalRuntimePolicy,
    load_default_pareto_viability_floor,
    load_eval_runtime_policy,
)
from adapters.eval_parts.faults.infra_faults import is_infra_fault_metric
from adapters.eval_parts.scoring.metrics import passing_latency_ms

_SKEW_GAP = 0.5

_MIN_PANEL = 2


def _num(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    return float(value)


def _evaluable(runs: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [run for run in runs if not run.get("checker_infra") and not is_infra_fault_metric(run)]


def _split_by_tokens(
    runs: Sequence[Mapping[str, Any]],
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    values = [_num(run.get("output_tokens")) for run in runs]
    midpoint = float(statistics.median(values)) if values else 0.0
    concise = [run for run in runs if _num(run.get("output_tokens")) <= midpoint]
    bloated = [run for run in runs if _num(run.get("output_tokens")) > midpoint]
    return (concise, bloated) if concise and bloated else ([], [])


def _verbosity_bias(runs: Sequence[Mapping[str, Any]]) -> bool:
    graded = [run for run in _evaluable(runs) if "benchmark_passed" in run]
    concise, bloated = _split_by_tokens(graded)
    if not concise or not bloated:
        return False
    concise_blocked = any(
        run.get("benchmark_passed") and str(run.get("agreement_status") or "") != "agreed"
        for run in concise
    )
    bloated_approved = any(
        not run.get("benchmark_passed") and str(run.get("agreement_status") or "") == "agreed"
        for run in bloated
    )
    return concise_blocked and bloated_approved


def _checker_rates(runs: Sequence[Mapping[str, Any]]) -> dict[str, float]:
    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for run in _evaluable(runs):
        checker = str(run.get("checker_slot_id") or "").strip()
        if checker:
            grouped[checker].append(run)
    return {
        checker: round(
            sum(int(str(run.get("agreement_status") or "") == "agreed") for run in items)
            / len(items),
            4,
        )
        for checker, items in sorted(grouped.items())
        if items
    }


def _positional_bias(runs: Sequence[Mapping[str, Any]]) -> bool:
    by_case: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for run in _evaluable(runs):
        case_id = str(run.get("case_id") or "").strip()
        checker = str(run.get("checker_slot_id") or "").strip()
        if case_id and checker:
            by_case[case_id].append((checker, str(run.get("agreement_status") or "")))
    for items in by_case.values():
        checkers = {checker for checker, _agreement in items}
        agreements = {agreement for _checker, agreement in items}
        if len(checkers) >= _MIN_PANEL and len(agreements) >= _MIN_PANEL:
            return True
    return False


def calibrate_multi_judge_bias(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Flag verbosity bias and checker-skew on rotated multi-judge runs."""
    rates = _checker_rates(runs)
    values = list(rates.values())
    skew = len(values) >= _MIN_PANEL and max(values) - min(values) >= _SKEW_GAP
    return {
        "verbosity_bias": _verbosity_bias(runs),
        "checker_skew": skew,
        "positional_bias": _positional_bias(runs),
        "checker_agreement_rates": rates,
        "sample_count": len(runs),
    }


DEFAULT_PARETO_VIABILITY_FLOOR = load_default_pareto_viability_floor()


def _median(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    return float(statistics.median(values))


def _domain_name(run: Mapping[str, Any]) -> str:
    return str(run.get("domain") or run.get("suite_id") or "").strip()


def _passed(run: Mapping[str, Any]) -> bool:
    if "benchmark_passed" in run:
        return bool(run.get("benchmark_passed"))
    return (
        str(run.get("status") or "") == "ok" and str(run.get("agreement_status") or "") == "agreed"
    )


def _mean(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    return sum(values) / len(values)


def _positive_unit(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if number > 0.0 else None


def declared_viability_floor(runs: Sequence[Mapping[str, Any]]) -> float | None:
    """Return the strictest suite-declared Pareto floor present on ``runs``."""
    found = [
        floor
        for run in runs
        if isinstance(run, Mapping)
        and (floor := _positive_unit(run.get("pareto_viability_floor"))) is not None
    ]
    return min(found) if found else None


def resolve_viability_floor(
    rows: Sequence[Mapping[str, Any]],
    runs: Sequence[Mapping[str, Any]] = (),
    explicit: Any = None,
) -> float:
    """Return a declared Pareto viability floor, or the default half-pass bar."""
    declared = _positive_unit(explicit)
    if declared is not None:
        return declared
    found = [
        floor
        for source in (*rows, *runs)
        if isinstance(source, Mapping)
        and (floor := _positive_unit(source.get("pareto_viability_floor"))) is not None
    ]
    return min(found) if found else DEFAULT_PARETO_VIABILITY_FLOOR


def _opt_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _viable_row(
    row: Mapping[str, Any],
    floor: float,
    *,
    min_samples: int,
    max_infra_rate: float,
) -> bool:
    rate = _num(row.get("pass_rate"))
    if rate <= 0.0 or rate < floor:
        return False
    med = row.get("median_latency_ms")
    if med is None or _num(med) <= 0.0:
        return False
    cap_runs = _opt_int(row.get("capability_runs"))
    if cap_runs is not None and cap_runs < min_samples:
        return False
    infra_runs = _opt_int(row.get("infra_fault_runs"))
    total_runs = _opt_int(row.get("runs"))
    return not (
        infra_runs is not None
        and total_runs is not None
        and total_runs > 0
        and (infra_runs / float(total_runs)) > max_infra_rate
    )


def _passing_median_ms(
    slot_id: str, runs: Sequence[Mapping[str, Any]], fallback: float | None
) -> float | None:
    samples = [
        float(latency)
        for run in runs
        if str(run.get("slot_id") or "") == slot_id
        and (latency := passing_latency_ms(run)) is not None
    ]
    if samples:
        return round(_median(samples), 1)
    if fallback is not None and fallback > 0.0:
        return round(float(fallback), 1)
    return None


def _capability_row(runs: Sequence[Mapping[str, Any]]) -> dict[str, float]:
    graded = _evaluable(runs)
    latencies = [
        float(latency) for run in graded if (latency := passing_latency_ms(run)) is not None
    ]
    if not latencies:
        latencies = [
            float(latency)
            for run in graded
            if (latency := passing_latency_ms(run, include_cold_load=True)) is not None
        ]
    sample = graded or list(runs)
    return {
        "pass_rate": round(sum(int(_passed(run)) for run in graded) / len(graded), 4)
        if graded
        else 0.0,
        "median_latency_ms": round(_median(latencies), 1),
        "avg_output_tokens": round(_mean([_num(run.get("output_tokens")) for run in sample]), 1),
        "estimated_cost_usd": round(
            _mean([_num(run.get("estimated_cost_usd")) for run in sample]), 6
        ),
    }


def domain_capability_scores(runs: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Return per-slot, per-domain pass rate, latency, tokens, and estimated cost."""
    grouped: dict[str, dict[str, list[Mapping[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for run in runs:
        slot_id = str(run.get("slot_id") or "").strip()
        domain = _domain_name(run)
        if not slot_id or not domain or domain == "all":
            continue
        grouped[slot_id][domain].append(run)
    return {
        slot_id: {domain: _capability_row(items) for domain, items in sorted(domains.items())}
        for slot_id, domains in sorted(grouped.items())
    }


def _cost_by_slot(runs: Sequence[Mapping[str, Any]]) -> dict[str, float]:
    grouped: dict[str, list[float]] = defaultdict(list)
    for run in runs:
        slot_id = str(run.get("slot_id") or "").strip()
        if slot_id:
            grouped[slot_id].append(_num(run.get("estimated_cost_usd")))
    return {slot_id: round(_mean(values), 6) for slot_id, values in grouped.items()}


def finops_rows(
    summary: Mapping[str, Any], runs: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Build one FinOps row per evaluated slot from the sweep summary."""
    by_slot = summary.get("by_slot")
    if not isinstance(by_slot, Mapping):
        return []
    costs = _cost_by_slot(runs)
    rows: list[dict[str, Any]] = []
    for slot_id, stats in sorted(by_slot.items()):
        if not isinstance(stats, Mapping):
            continue
        raw_med = stats.get("median_latency_ms")
        fallback = (
            float(raw_med)
            if isinstance(raw_med, int | float) and not isinstance(raw_med, bool) and raw_med > 0
            else None
        )
        rows.append(
            {
                "slot_id": str(slot_id),
                "pass_rate": _num(stats.get("pass_rate")),
                "median_latency_ms": _passing_median_ms(str(slot_id), runs, fallback),
                "estimated_cost_usd": costs.get(str(slot_id), 0.0),
                "capability_runs": _opt_int(stats.get("capability_runs")),
                "infra_fault_runs": _opt_int(stats.get("infra_fault_runs")),
                "runs": _opt_int(stats.get("runs")),
            }
        )
    return rows


def _dominates(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """Return True when ``left`` is at least as strong on every axis and better on one."""
    better_or_equal = (
        _num(left.get("pass_rate")) >= _num(right.get("pass_rate"))
        and _num(left.get("median_latency_ms")) <= _num(right.get("median_latency_ms"))
        and _num(left.get("estimated_cost_usd")) <= _num(right.get("estimated_cost_usd"))
    )
    strictly_better = (
        _num(left.get("pass_rate")) > _num(right.get("pass_rate"))
        or _num(left.get("median_latency_ms")) < _num(right.get("median_latency_ms"))
        or _num(left.get("estimated_cost_usd")) < _num(right.get("estimated_cost_usd"))
    )
    return better_or_equal and strictly_better


def pareto_frontier(
    rows: Sequence[Mapping[str, Any]],
    *,
    viability_floor: Any = None,
    runs: Sequence[Mapping[str, Any]] = (),
    policy: EvalRuntimePolicy | None = None,
) -> list[str]:
    """Return viable slot ids with positive latency, sample floor, and bounded infra faults."""
    pol = policy or load_eval_runtime_policy()
    floor = resolve_viability_floor(rows, runs, viability_floor)
    viable = [
        row
        for row in rows
        if _viable_row(
            row,
            floor,
            min_samples=pol.min_samples_for_pareto,
            max_infra_rate=pol.max_infra_fault_rate_for_fast_reliable,
        )
    ]
    frontier: list[str] = []
    for row in viable:
        slot_id = str(row.get("slot_id") or "")
        if not slot_id:
            continue
        dominated = any(
            _dominates(other, row) for other in viable if str(other.get("slot_id") or "") != slot_id
        )
        if not dominated:
            frontier.append(slot_id)
    return sorted(frontier)


def attach_finops_profile(
    summary: Mapping[str, Any], runs: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Add domain scores, Pareto flags, and bias calibration to a sweep summary."""
    profile = dict(summary)
    declared = declared_viability_floor(runs)
    if declared is not None and _positive_unit(profile.get("pareto_viability_floor")) is None:
        profile["pareto_viability_floor"] = declared
    rows = finops_rows(profile, runs)
    frontier = pareto_frontier(
        rows, viability_floor=profile.get("pareto_viability_floor"), runs=runs
    )
    costs = {str(row["slot_id"]): row["estimated_cost_usd"] for row in rows}
    by_slot = profile.get("by_slot")
    if isinstance(by_slot, dict):
        for slot_id, stats in by_slot.items():
            if isinstance(stats, dict):
                stats["on_pareto_frontier"] = str(slot_id) in set(frontier)
                stats["estimated_cost_usd"] = costs.get(str(slot_id), 0.0)
    profile["domain_scores"] = domain_capability_scores(runs)
    profile["pareto_frontier"] = frontier
    profile["bias_calibration"] = calibrate_multi_judge_bias(runs)
    return profile


def disagreement_lines(runs: Sequence[Any]) -> list[str]:
    """Summarize rubric misses and checker disagreements per drafter slot."""
    grouped: dict[str, list[str]] = defaultdict(list)
    seen: set[tuple[str, str, str]] = set()
    for run in runs:
        if not isinstance(run, Mapping) or run.get("checker_infra") or is_infra_fault_metric(run):
            continue
        slot_id = str(run.get("slot_id") or "").strip()
        case_id = str(run.get("case_id") or "").strip()
        if not slot_id or not case_id:
            continue
        if run.get("benchmark_passed") is False:
            kind = "rubric"
        elif str(run.get("agreement_status") or "") == "disagreement_flagged":
            kind = "checker disagreement"
        else:
            continue
        key = (slot_id, case_id, kind)
        if key in seen:
            continue
        seen.add(key)
        grouped[slot_id].append(f"{case_id} {kind}")
    if not grouped:
        return []
    return [f"- {slot_id}: {', '.join(grouped[slot_id])}" for slot_id in sorted(grouped)]


def format_pareto_line(frontier: Sequence[str]) -> str:
    """Return one scoreboard line naming the non-dominated slots."""
    names = [str(slot_id) for slot_id in frontier if str(slot_id).strip()]
    if not names:
        return ""
    return "Pareto frontier: " + ", ".join(names)


__all__ = [
    "DEFAULT_PARETO_VIABILITY_FLOOR",
    "attach_finops_profile",
    "calibrate_multi_judge_bias",
    "declared_viability_floor",
    "disagreement_lines",
    "domain_capability_scores",
    "finops_rows",
    "format_pareto_line",
    "pareto_frontier",
    "resolve_viability_floor",
]
