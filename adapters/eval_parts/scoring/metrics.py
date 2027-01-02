"""Single-run eval metric extraction and RL trajectory normalization."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from adapters.eval_parts.execution.job_guards import (
    classify_fault_owner,
    clean_failure_ids,
    extract_case_dimension_fields,
)
from adapters.eval_parts.execution.runtime_policy import (
    attach_cold_load_overhead,
    resolve_job_local_load_state,
)
from adapters.eval_parts.faults.checker_faults import (
    checker_fault_from_trajectory,
    checker_infra_active,
    report_has_failure,
    verdict_is_valid,
)
from adapters.eval_parts.faults.failure_reasons import (
    BILLING_REQUIRED_STATUS_CODE,
    RATE_LIMIT_STATUS_CODE,
    classify_specific_failure_reason,
    extract_http_diagnostics,
    part_failure_id,
    trajectory_failure_reason,
)
from adapters.eval_parts.faults.infra_faults import (
    BILLING_FAILURE_REASONS,
    extract_rate_limit_metadata,
    is_infra_fault_metric,
    is_neutral_reward_metric,
    trajectory_fault_flags,
)
from adapters.eval_parts.faults.infra_faults import CHECKER_INFRA_IDS as _CHECKER_INFRA_IDS
from adapters.eval_parts.faults.quarantine import is_dead_model_error, is_transient_error
from adapters.eval_parts.faults.runtime_exclusions import (
    estimated_run_cost,
    resolve_fault_class_and_reason,
)
from adapters.eval_parts.scheduling.exploration_pools import (
    extract_trajectory_error_context,
    extract_trajectory_upstream_model,
    parse_step_case_fields,
)
from adapters.eval_parts.scheduling.variants import (
    VARIANT_STEP_PREFIX,
    isolate_variant_slot,
    variant_step_name,
)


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


def _num_int(v: Any) -> int:
    return max(0, int(v)) if isinstance(v, int | float) and not isinstance(v, bool) else 0


def _num_float(v: Any) -> float:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else 0.0


def _opt_str(mapping: Mapping[str, Any], key: str) -> str | None:
    return str(mapping.get(key) or "").strip() or None


def _opt_bool(mapping: Mapping[str, Any], key: str) -> bool | None:
    return val if isinstance((val := mapping.get(key)), bool) else None


def _attach_optional_trajectory_fields(
    row: dict[str, Any], record: Mapping[str, Any], bench: bool | None, screen: bool | None
) -> None:
    if isinstance(raw_fc := record.get("failed_checks"), list) and raw_fc:
        row["failed_checks"] = [str(c).strip() for c in raw_fc if str(c).strip()]
    row["infra_fault"] = is_infra_fault_metric(row)
    if bench is not None:
        row["benchmark_passed"] = bench
    if screen is not None:
        row["screen_passed"] = screen
    if is_neutral_reward_metric(row):
        row["reward_signal"] = None


def _resolve_traj_outcome(
    record: Mapping[str, Any],
    ce: Mapping[str, Any],
    *,
    bench_flag: bool | None,
    screen_flag: bool | None,
) -> dict[str, Any]:
    traj_status = str(record.get("status") or "blocked").strip()
    ok_st = traj_status in {"reviewed", "committed", "ok"}
    agreement = str(ce.get("agreement_status") or ("agreed" if ok_st else "blocked")).strip()
    fids = clean_failure_ids(record.get("failure_ids"))
    http_code, err_detail, fault_class, explicit_reason = extract_trajectory_error_context(record)
    gate_passed = bool(ce.get("gate_passed", traj_status != "blocked"))
    verdict_valid = agreement in {"agreed", "disagreement_flagged"} and gate_passed
    ok_run = ok_st and agreement == "agreed"
    status = "ok" if ok_run else "blocked"
    is_checker, checker_fids = checker_fault_from_trajectory(
        record, ce, fids, ok_run, checker_infra_ids=_CHECKER_INFRA_IDS
    )
    if is_checker:
        return checker_fault_metric_fields(
            status=status,
            agreement=agreement,
            verdict_valid=verdict_valid,
            checker_fids=checker_fids,
            failure_reason="checker_unavailable",
        )
    reason = trajectory_failure_reason(
        status,
        agreement,
        fids,
        gate_passed and not verdict_valid,
        status_code=http_code,
        error_detail=err_detail,
        fault_class=fault_class,
        explicit_reason=explicit_reason,
        benchmark_passed=bench_flag,
        screen_passed=screen_flag,
    )
    rl, billing, transient, dead = trajectory_fault_flags(fids, reason)
    owner = None if ok_run else "drafter"
    return {
        "status": status,
        "agreement_status": agreement,
        "verdict_valid": verdict_valid,
        "fault_owner": owner,
        "fault_role": owner,
        "checker_infra": False,
        "checker_failure_ids": [],
        "rate_limited": rl,
        "billing_required": billing,
        "dead_model": dead,
        "transient_error": transient,
        "failure_reason": reason,
        "fault_class": fault_class,
        "last_http_status": http_code,
        "last_error_reason": err_detail,
        "reward_signal": _num_float(record.get("reward_signal")),
    }


def trajectory_to_run_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize one ``rl_trajectory_record`` mapping into a digestable run metric dict."""
    ce = _as_map(record.get("checker_evaluation"))
    raw_step = str(record.get("step_name") or "")
    base_slot = str(
        record.get("selected_model_id")
        or record.get("slot_id")
        or ce.get("drafter_model_id")
        or "unknown"
    ).strip()
    upstream = extract_trajectory_upstream_model(record)
    is_variant = bool(
        raw_step.startswith(VARIANT_STEP_PREFIX)
        or record.get("variant_run")
        or record.get("is_exploration_variant")
        or _opt_str(record, "upstream_model_override")
    )
    slot_id = isolate_variant_slot(base_slot, raw_step, upstream, is_variant=is_variant)
    case_id, role_id, skill_id = parse_step_case_fields(raw_step, VARIANT_STEP_PREFIX)
    bench_flag, screen_flag = (
        _opt_bool(record, "benchmark_passed"),
        _opt_bool(record, "screen_passed"),
    )
    drafter_lat = _num_int(ce.get("drafter_latency_ms"))
    row: dict[str, Any] = {
        "slot_id": slot_id,
        "base_slot_id": base_slot.split("[", 1)[0],
        "upstream_model": upstream,
        "upstream_model_override": _opt_str(record, "upstream_model_override")
        or (upstream if is_variant else None),
        "step_name": raw_step,
        "variant_run": is_variant,
        "checker_slot_id": _opt_str(ce, "checker_model_id"),
        "case_id": case_id,
        "role_id": role_id,
        "skill_id": skill_id,
        "tool_id": _opt_str(record, "tool_id"),
        "input_format_id": _opt_str(record, "input_format_id"),
        "output_format_id": _opt_str(record, "output_format_id"),
        "latency_ms": drafter_lat if drafter_lat > 0 else _num_int(record.get("latency_ms")),
        "input_tokens": _num_int(record.get("input_tokens")),
        "output_tokens": _num_int(record.get("output_tokens")),
        "timestamp_utc": _opt_str(record, "timestamp_utc") or _opt_str(record, "recorded_at_utc"),
        **_resolve_traj_outcome(record, ce, bench_flag=bench_flag, screen_flag=screen_flag),
    }
    _attach_optional_trajectory_fields(row, record, bench_flag, screen_flag)
    return row


def _as_map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def is_rate_limited_report(report: Mapping[str, Any]) -> bool:
    """Return True when drafter, checker, or trajectory signals HTTP 429 or rate limiting."""
    return report_has_failure(report, "rate_limit_exceeded", part_failure_id_fn=part_failure_id)


def is_billing_required_report(report: Mapping[str, Any]) -> bool:
    """Return True when drafter, checker, or trajectory signals HTTP 402 billing required."""
    return any(
        report_has_failure(report, fid, part_failure_id_fn=part_failure_id)
        for fid in BILLING_FAILURE_REASONS
    )


extract_failure_reason = classify_specific_failure_reason


def _run_fault_fields(
    report: Mapping[str, Any],
    *,
    drafter: Mapping[str, Any],
    checker: Mapping[str, Any],
    gates: Mapping[str, Any],
    traj: Mapping[str, Any],
) -> dict[str, Any]:
    verdict_ok = verdict_is_valid(report, checker)
    agreement = str(report.get("agreement_status") or "blocked").strip()
    status = "ok" if report.get("status") == "ok" and agreement == "agreed" else "blocked"
    infra = checker_infra_active(drafter, checker, gates, part_failure_id_fn=part_failure_id)
    if infra:
        cfids = list(dict.fromkeys([infra, *clean_failure_ids(gates.get("failure_ids"))]))
        return {
            **checker_fault_metric_fields(
                status=status,
                agreement=agreement,
                verdict_valid=verdict_ok,
                checker_fids=cfids,
                failure_reason=infra,
            ),
            "fault_attribution": None,
            "retry_after_seconds": None,
            "quota_source": None,
        }
    rl, billing = is_rate_limited_report(report), is_billing_required_report(report)
    owner = (
        classify_fault_owner(
            drafter,
            checker,
            gates,
            agreement,
            checker_infra_ids=_CHECKER_INFRA_IDS,
            failure_id_fn=part_failure_id,
        )
        if status != "ok"
        else None
    )
    reason = (
        None
        if status == "ok" and verdict_ok
        else extract_failure_reason(
            report, verdict_valid=verdict_ok, rate_limited=rl, billing_required=billing
        )
    )
    http_code, err_reason = extract_http_diagnostics(drafter)
    retry_after, quota_source = extract_rate_limit_metadata(drafter)
    drafter_err, fault_attr = (
        _as_map(drafter.get("error")),
        _as_map(drafter.get("fault_attribution")),
    )
    fc_val, reason = resolve_fault_class_and_reason(drafter_err, fault_attr, reason, err_reason)
    return {
        "status": status,
        "agreement_status": agreement,
        "verdict_valid": verdict_ok,
        "fault_owner": owner,
        "fault_role": owner,
        "checker_failure_ids": [],
        "rate_limited": rl,
        "billing_required": billing,
        "dead_model": is_dead_model_error(drafter),
        "transient_error": is_transient_error(drafter),
        "checker_infra": False,
        "failure_reason": reason,
        "fault_class": fc_val,
        "fault_attribution": dict(fault_attr) if fault_attr else None,
        "last_http_status": http_code,
        "last_error_reason": err_reason,
        "retry_after_seconds": retry_after,
        "quota_source": quota_source,
        "reward_signal": float(traj.get("reward_signal", -1.0)),
    }


def extract_run_metric(
    job: Mapping[str, Any], report: Mapping[str, Any], *, local_slots: Any = None
) -> dict[str, Any]:
    """Build one compact per-run metric record from a gate-loop ``report``."""
    case, drafter = _as_map(job.get("case")), _as_map(report.get("drafter"))
    checker, gates = _as_map(report.get("mismatch_checker")), _as_map(report.get("gates"))
    metrics, traj = _as_map(report.get("metrics")), _as_map(report.get("rl_trajectory_record"))
    lat_ms = max(0, int(drafter.get("latency_ms") or metrics.get("total_latency_ms") or 0))
    local_load_state, is_cold = resolve_job_local_load_state(job, local_slots=local_slots)
    metric: dict[str, Any] = {
        "pass_index": int(job["pass_index"]),
        "tested_role": str(job["tested_role"]),
        "slot_id": str(job.get("display_slot_id") or job["slot_id"]),
        "base_slot_id": str(job["slot_id"]),
        "upstream_model": _opt_str(drafter, "upstream_model")
        or _opt_str(job, "upstream_model_override"),
        "upstream_model_override": job.get("upstream_model_override"),
        "checker_slot_id": str(job["checker_slot_id"]),
        "case_id": str(case["case_id"]),
        **extract_case_dimension_fields(case),
        "latency_ms": lat_ms,
        "local_load_state": local_load_state,
        "local_cold_load": is_cold,
        "cold_load_overhead_ms": None,
        "steady_state_latency_ms": None if is_cold else lat_ms,
        "input_tokens": max(
            0, int(drafter.get("input_tokens") or metrics.get("input_tokens") or 0)
        ),
        "output_tokens": max(
            0, int(drafter.get("output_tokens") or metrics.get("output_tokens") or 0)
        ),
        "thinking_tokens": _num_int(drafter.get("thinking_tokens")),
        "timestamp_utc": _opt_str(traj, "timestamp_utc") or _opt_str(report, "timestamp_utc"),
        "estimated_cost_usd": estimated_run_cost(drafter, metrics, traj),
        **_run_fault_fields(report, drafter=drafter, checker=checker, gates=gates, traj=traj),
    }
    metric["infra_fault"] = is_infra_fault_metric(metric)
    if is_neutral_reward_metric(metric):
        metric["reward_signal"] = None
    return metric


__all__ = [
    "BILLING_REQUIRED_STATUS_CODE",
    "RATE_LIMIT_STATUS_CODE",
    "VARIANT_STEP_PREFIX",
    "attach_cold_load_overhead",
    "extract_failure_reason",
    "extract_run_metric",
    "is_billing_required_report",
    "is_rate_limited_report",
    "passing_latency_ms",
    "trajectory_to_run_record",
    "variant_step_name",
]
