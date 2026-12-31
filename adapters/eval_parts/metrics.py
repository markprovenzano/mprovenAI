"""Per-run metric extraction for Drafter-Checker-Gate eval sweep results."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from adapters.model_check_parts.verdict import validate_audit_verdict

from .exploration_cli import (
    extract_trajectory_error_context,
    extract_trajectory_upstream_model,
    parse_step_case_fields,
)
from .failure_reasons import (
    BILLING_REQUIRED_STATUS_CODE,
    RATE_LIMIT_STATUS_CODE,
    classify_specific_failure_reason,
    extract_http_diagnostics,
    part_failure_id,
    trajectory_failure_reason,
)
from .infra_fault_constants import (
    AUTH_FAILURE_REASONS,
    BILLING_FAILURE_REASONS,
    TIMEOUT_FAILURE_REASONS,
    TRANSIENT_UPSTREAM_5XX_REASONS,
    UNREACHABLE_FAILURE_REASONS,
    trajectory_fault_flags,
)
from .infra_faults import (
    extract_rate_limit_metadata,
    is_infra_fault_metric,
    is_neutral_reward_metric,
)
from .job_guards import classify_fault_owner, clean_failure_ids, extract_case_dimension_fields
from .quarantine import is_dead_model_error, is_transient_error
from .runtime_exclusions import estimated_run_cost, resolve_fault_class_and_reason
from .runtime_policy import attach_cold_load_overhead, resolve_job_local_load_state

VARIANT_STEP_PREFIX = "eval_variant_"
_CHECKER_INFRA_IDS = (
    frozenset({"model_unavailable", "rate_limit_exceeded"})
    | UNREACHABLE_FAILURE_REASONS
    | TIMEOUT_FAILURE_REASONS
    | TRANSIENT_UPSTREAM_5XX_REASONS
    | AUTH_FAILURE_REASONS
    | BILLING_FAILURE_REASONS
)


def _num_int(v: Any) -> int:
    return max(0, int(v)) if isinstance(v, int | float) and not isinstance(v, bool) else 0


def _num_float(v: Any) -> float:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else 0.0


def _response_passed(run: Mapping[str, Any]) -> bool:
    if run.get("benchmark_passed") is False or run.get("screen_passed") is False:
        return False
    if "benchmark_passed" in run:
        return bool(run["benchmark_passed"])
    if "screen_passed" in run:
        return bool(run["screen_passed"]) and run.get("status") == "ok"
    return run.get("status") == "ok" and run.get("agreement_status") == "agreed"


def passing_latency_ms(run: Mapping[str, Any], *, include_cold_load: bool = False) -> int | None:
    """Return steady-state latency for one passing response, omitting cold-load runs by default."""
    if run.get("checker_infra") or not _response_passed(run):
        return None
    if not include_cold_load and bool(run.get("local_cold_load")):
        return None
    val = run.get("latency_ms")
    return (
        int(val) if isinstance(val, int | float) and not isinstance(val, bool) and val > 0 else None
    )


def variant_step_name(step_name: str) -> str:
    """Prefix a sweep step so variant trajectories stay distinct from the base slot."""
    clean = step_name.strip() or "trajectory_step"
    return clean if clean.startswith(VARIANT_STEP_PREFIX) else f"{VARIANT_STEP_PREFIX}{clean}"


def _isolate_variant_slot(
    slot_id: str, step_name: str, upstream_model: str | None = None, *, is_variant: bool = False
) -> str:
    clean_slot = slot_id.strip()
    if not clean_slot or ("[" in clean_slot and clean_slot.endswith("]")):
        return clean_slot
    if not (is_variant or step_name.startswith(VARIANT_STEP_PREFIX)):
        return clean_slot
    clean_up = upstream_model.strip() if isinstance(upstream_model, str) else ""
    return f"{clean_slot}[{clean_up}]" if clean_up else f"{clean_slot}[eval_variant]"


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
    slot_id = _isolate_variant_slot(base_slot, raw_step, upstream, is_variant=is_variant)
    case_id, role_id, skill_id = parse_step_case_fields(raw_step, VARIANT_STEP_PREFIX)
    traj_status = str(record.get("status") or "blocked").strip()
    ok_st = traj_status in {"reviewed", "committed", "ok"}
    agreement = str(ce.get("agreement_status") or ("agreed" if ok_st else "blocked")).strip()
    fids = clean_failure_ids(record.get("failure_ids"))
    http_code, err_detail, fault_class, explicit_reason = extract_trajectory_error_context(record)
    gate_passed = bool(ce.get("gate_passed", traj_status != "blocked"))
    verdict_valid = agreement in {"agreed", "disagreement_flagged"} and gate_passed
    ok_run = ok_st and agreement == "agreed"
    status = "ok" if ok_run else "blocked"
    bench_flag = _opt_bool(record, "benchmark_passed")
    screen_flag = _opt_bool(record, "screen_passed")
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
    rate_limited, billing, transient, dead = trajectory_fault_flags(fids, reason)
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
        "status": status,
        "agreement_status": agreement,
        "verdict_valid": verdict_valid,
        "fault_owner": None if ok_run else "drafter",
        "latency_ms": drafter_lat if drafter_lat > 0 else _num_int(record.get("latency_ms")),
        "input_tokens": _num_int(record.get("input_tokens")),
        "output_tokens": _num_int(record.get("output_tokens")),
        "rate_limited": rate_limited,
        "billing_required": billing,
        "dead_model": dead,
        "transient_error": transient,
        "failure_reason": reason,
        "fault_class": fault_class,
        "last_http_status": http_code,
        "last_error_reason": err_detail,
        "timestamp_utc": _opt_str(record, "timestamp_utc") or _opt_str(record, "recorded_at_utc"),
        "reward_signal": _num_float(record.get("reward_signal")),
    }
    _attach_optional_trajectory_fields(row, record, bench_flag, screen_flag)
    return row


def _verdict_is_valid(report: Mapping[str, Any], checker: Mapping[str, Any]) -> bool:
    if report.get("deterministic_canary_graded"):
        return (
            bool(report["canary_verdict_valid"])
            if "canary_verdict_valid" in report
            else not validate_audit_verdict(report.get("normalized_audit_verdict"))
        )
    return checker.get("status") == "ok" and not validate_audit_verdict(checker.get("parsed_json"))


def _checker_infra_active(
    drafter: Mapping[str, Any], checker: Mapping[str, Any], gates: Mapping[str, Any]
) -> str | None:
    if drafter.get("status") != "ok" or (gates and not bool(gates.get("passed", True))):
        return None
    fid = part_failure_id(checker)
    return fid if fid in _CHECKER_INFRA_IDS else None


def _as_map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _report_has_failure(report: Mapping[str, Any], target_fid: str) -> bool:
    parts = (report.get("drafter"), report.get("mismatch_checker"))
    if any(part_failure_id(p) == target_fid for p in parts):
        return True
    fids = _as_map(report.get("rl_trajectory_record")).get("failure_ids")
    return isinstance(fids, list) and target_fid in fids


def is_rate_limited_report(report: Mapping[str, Any]) -> bool:
    """Return True when drafter, checker, or trajectory signals HTTP 429 or rate limiting."""
    return _report_has_failure(report, "rate_limit_exceeded")


def is_billing_required_report(report: Mapping[str, Any]) -> bool:
    """Return True when drafter, checker, or trajectory signals HTTP 402 billing required."""
    return any(_report_has_failure(report, fid) for fid in BILLING_FAILURE_REASONS)


extract_failure_reason = classify_specific_failure_reason


def extract_run_metric(
    job: Mapping[str, Any], report: Mapping[str, Any], *, local_slots: Any = None
) -> dict[str, Any]:
    """Build one compact per-run metric record from a gate-loop ``report``."""
    case = _as_map(job.get("case"))
    drafter = _as_map(report.get("drafter"))
    checker = _as_map(report.get("mismatch_checker"))
    gates = _as_map(report.get("gates"))
    metrics = _as_map(report.get("metrics"))
    traj = _as_map(report.get("rl_trajectory_record"))
    verdict_ok = _verdict_is_valid(report, checker)
    rate_limited = is_rate_limited_report(report)
    billing_required = is_billing_required_report(report)
    agreement = str(report.get("agreement_status") or "blocked").strip()
    status = "ok" if report.get("status") == "ok" and agreement == "agreed" else "blocked"
    infra = _checker_infra_active(drafter, checker, gates)
    fault_owner = "checker" if infra else None
    if not infra and status != "ok":
        fault_owner = classify_fault_owner(
            drafter,
            checker,
            gates,
            agreement,
            checker_infra_ids=_CHECKER_INFRA_IDS,
            failure_id_fn=part_failure_id,
        )
    lat_ms = max(0, int(drafter.get("latency_ms") or metrics.get("total_latency_ms") or 0))
    local_load_state, is_cold = resolve_job_local_load_state(job, local_slots=local_slots)
    in_tok = max(0, int(drafter.get("input_tokens") or metrics.get("input_tokens") or 0))
    out_tok = max(0, int(drafter.get("output_tokens") or metrics.get("output_tokens") or 0))
    failure_reason = infra
    if not infra and not (status == "ok" and verdict_ok):
        failure_reason = extract_failure_reason(
            report,
            verdict_valid=verdict_ok,
            rate_limited=rate_limited,
            billing_required=billing_required,
        )
    last_http_status, last_error_reason = extract_http_diagnostics(drafter)
    retry_after, quota_source = extract_rate_limit_metadata(drafter)
    drafter_err = _as_map(drafter.get("error"))
    fault_attr = _as_map(drafter.get("fault_attribution"))
    fc_val, failure_reason = resolve_fault_class_and_reason(
        drafter_err, fault_attr, failure_reason, last_error_reason
    )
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
        "status": status,
        "agreement_status": agreement,
        "verdict_valid": verdict_ok,
        "fault_owner": fault_owner,
        "latency_ms": lat_ms,
        "local_load_state": local_load_state,
        "local_cold_load": is_cold,
        "cold_load_overhead_ms": None,
        "steady_state_latency_ms": None if is_cold else lat_ms,
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "thinking_tokens": _num_int(drafter.get("thinking_tokens")),
        "rate_limited": rate_limited,
        "billing_required": billing_required,
        "dead_model": is_dead_model_error(drafter),
        "transient_error": is_transient_error(drafter),
        "checker_infra": bool(infra),
        "failure_reason": failure_reason,
        "fault_class": fc_val,
        "fault_attribution": dict(fault_attr) if fault_attr else None,
        "last_http_status": last_http_status,
        "last_error_reason": last_error_reason,
        "retry_after_seconds": retry_after,
        "quota_source": quota_source,
        "timestamp_utc": _opt_str(traj, "timestamp_utc") or _opt_str(report, "timestamp_utc"),
        "reward_signal": None if infra else float(traj.get("reward_signal", -1.0)),
        "estimated_cost_usd": estimated_run_cost(drafter, metrics, traj),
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
