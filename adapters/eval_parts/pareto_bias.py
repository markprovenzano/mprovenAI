"""Multi-judge verbosity, positional, and checker-skew bias calibration helpers."""

from __future__ import annotations

import statistics
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from .infra_faults import is_infra_fault_metric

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


__all__ = ["calibrate_multi_judge_bias"]
