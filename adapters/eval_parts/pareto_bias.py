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


EMPTY_SUMMARY_BUCKET: dict[str, Any] = {
    "runs": 0,
    "evaluable_runs": 0,
    "capability_runs": 0,
    "infra_fault_runs": 0,
    "skipped_cooling_runs": 0,
    "skipped_slot_timeout_runs": 0,
    "checker_fault_runs": 0,
    "passed_runs": 0,
    "pass_rate": 0.0,
    "capability_pass_rate": None,
    "verdict_compliance_rate": 0.0,
    "median_latency_ms": 0.0,
    "warm_runs": 0,
    "warm_p50_ms": None,
    "cold_load_runs": 0,
    "cold_load_latency_ms": None,
    "cold_load_p50_ms": None,
    "cold_load_overhead_ms": None,
    "avg_input_tokens": 0.0,
    "avg_output_tokens": 0.0,
    "total_input_tokens": 0,
    "total_output_tokens": 0,
    "rate_limit_hits": 0,
    "billing_required_hits": 0,
    "dead_model_hits": 0,
    "transient_error_hits": 0,
    "avg_reward": 0.0,
    "failure_reason": None,
    "fault_class": None,
    "last_http_status": None,
    "last_error_reason": None,
    "last_failure_at_utc": None,
    "last_success_at_utc": None,
    "upstream_model": None,
}


def _stat_i(stats: Mapping[str, Any], key: str) -> int:
    v = stats.get(key)
    return max(0, int(v)) if isinstance(v, int | float) and not isinstance(v, bool) else 0


def _stat_f(stats: Mapping[str, Any], key: str) -> float:
    v = stats.get(key)
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else 0.0


def build_slot_feedback_rows(
    slot_id: str,
    raw_stats: Mapping[str, Any],
    *,
    health: str,
    quarantined: bool,
    quarantine_reason: str | None,
) -> tuple[dict[str, Any], dict[str, Any], tuple[int, int, int]]:
    """Build ``(slot_outcome, observed_usage_row, (runs, in_tok, out_tok))``."""
    runs, in_tok, out_tok = (
        _stat_i(raw_stats, "runs"),
        _stat_i(raw_stats, "total_input_tokens"),
        _stat_i(raw_stats, "total_output_tokens"),
    )
    rate_hits, billing_hits, dead_hits = (
        _stat_i(raw_stats, "rate_limit_hits"),
        _stat_i(raw_stats, "billing_required_hits"),
        _stat_i(raw_stats, "dead_model_hits"),
    )
    pass_rate = _stat_f(raw_stats, "pass_rate")
    is_q = health == "quarantined" or quarantined
    weight = 0.0 if is_q else round(pass_rate, 4)
    passthru = (
        "warm_p50_ms",
        "cold_load_p50_ms",
        "cold_load_overhead_ms",
        "cost_per_verified_success_usd",
        "upstream_model",
        "failure_reason",
        "fault_class",
        "last_http_status",
        "last_error_reason",
        "last_failure_at_utc",
        "last_success_at_utc",
    )
    outcome = {
        "model_id": slot_id,
        "sample_count": runs,
        "pass_rate": pass_rate,
        "verdict_compliance_rate": _stat_f(raw_stats, "verdict_compliance_rate"),
        "median_latency_ms": _stat_f(raw_stats, "median_latency_ms"),
        "warm_runs": _stat_i(raw_stats, "warm_runs"),
        "cold_load_runs": _stat_i(raw_stats, "cold_load_runs"),
        "avg_output_tokens": _stat_f(raw_stats, "avg_output_tokens"),
        "avg_reward": _stat_f(raw_stats, "avg_reward"),
        "rate_limit_hits": rate_hits,
        "rate_limited": rate_hits > 0,
        "billing_required_hits": billing_hits,
        "billing_required": billing_hits > 0 or health == "billing_required",
        "dead_model_hits": dead_hits,
        "quarantined": is_q,
        "quarantine_reason": quarantine_reason,
        "routing_weight": weight,
        "health_status": health,
        "estimated_cost_usd": _stat_f(raw_stats, "estimated_cost_usd"),
        "on_pareto_frontier": bool(raw_stats.get("on_pareto_frontier")),
        **{k: raw_stats.get(k) for k in passthru},
    }
    usage = {
        "model_id": slot_id,
        "requests": runs,
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "total_tokens": in_tok + out_tok,
        "pass_rate": pass_rate,
        "rate_limit_hits": rate_hits,
        "rate_limited": rate_hits > 0,
        "billing_required_hits": billing_hits,
        "billing_required": billing_hits > 0 or health == "billing_required",
        "quarantined": is_q,
        "routing_weight": weight,
        "health_status": health,
    }
    return outcome, usage, (runs, in_tok, out_tok)


def _response_passed_metric(run: Mapping[str, Any]) -> bool:
    if run.get("benchmark_passed") is False or run.get("screen_passed") is False:
        return False
    if "benchmark_passed" in run:
        return bool(run["benchmark_passed"])
    if "screen_passed" in run:
        return bool(run["screen_passed"]) and run.get("status") == "ok"
    return run.get("status") == "ok" and run.get("agreement_status") == "agreed"


def passing_latency_ms(run: Mapping[str, Any], *, include_cold_load: bool = False) -> int | None:
    """Return steady-state latency for one passing response, omitting cold-load runs by default."""
    if run.get("checker_infra") or not _response_passed_metric(run):
        return None
    if not include_cold_load and bool(run.get("local_cold_load")):
        return None
    val = run.get("latency_ms")
    return (
        int(val) if isinstance(val, int | float) and not isinstance(val, bool) and val > 0 else None
    )


def checker_fault_metric_fields(
    *,
    status: str,
    agreement: str,
    verdict_valid: bool,
    checker_fids: list[str],
    failure_reason: str,
) -> dict[str, Any]:
    """Return neutral checker-attributed metric fields for trajectory or live runs."""
    return {
        "status": status,
        "agreement_status": agreement,
        "verdict_valid": verdict_valid,
        "fault_owner": "checker",
        "fault_role": "checker",
        "checker_infra": True,
        "checker_failure_ids": checker_fids,
        "rate_limited": False,
        "billing_required": False,
        "dead_model": False,
        "transient_error": False,
        "failure_reason": failure_reason,
        "fault_class": None,
        "last_http_status": None,
        "last_error_reason": None,
        "reward_signal": None,
    }


__all__ = [
    "EMPTY_SUMMARY_BUCKET",
    "build_slot_feedback_rows",
    "calibrate_multi_judge_bias",
    "checker_fault_metric_fields",
    "passing_latency_ms",
]
