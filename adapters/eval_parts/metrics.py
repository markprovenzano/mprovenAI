"""Per-run metric extraction for Drafter-Checker-Gate eval sweep results."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from adapters.model_check_parts.fault_classification import is_non_chat_endpoint_error
from adapters.model_check_parts.verdict import validate_audit_verdict

from .failure_reasons import (
    BILLING_REQUIRED_STATUS_CODE,
    RATE_LIMIT_STATUS_CODE,
    classify_specific_failure_reason,
    extract_http_diagnostics,
    part_failure_id,
    trajectory_failure_reason,
)
from .infra_fault_constants import TRANSIENT_UPSTREAM_5XX_REASONS
from .infra_faults import (
    extract_rate_limit_metadata,
    is_infra_fault_metric,
    is_neutral_reward_metric,
)
from .quarantine import is_dead_model_error, is_transient_error
from .runtime_policy import (
    attach_cold_load_overhead,
    parse_step_case_fields,
    resolve_job_local_load_state,
)

VARIANT_STEP_PREFIX = "eval_variant_"
_CHECKER_INFRA_IDS = frozenset(
    {"model_unavailable", "endpoint_unreachable", "provider_timeout", "rate_limit_exceeded"}
)
_TRANSIENT_TRAJ_IDS = (
    frozenset({"provider_timeout", "endpoint_unreachable"}) | TRANSIENT_UPSTREAM_5XX_REASONS
)


def _num_int(v: Any) -> int:
    return max(0, int(v)) if isinstance(v, int | float) and not isinstance(v, bool) else 0


def _num_float(v: Any) -> float:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else 0.0


def _response_passed(run: Mapping[str, Any]) -> bool:
    if "benchmark_passed" in run:
        return bool(run.get("benchmark_passed"))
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


def _isolate_variant_slot(slot_id: str, step_name: str) -> str:
    return (
        f"{slot_id}[eval_variant]"
        if step_name.startswith(VARIANT_STEP_PREFIX) and slot_id
        else slot_id
    )


def _copy_bool_flag(dest: dict[str, Any], src: Mapping[str, Any], key: str) -> None:
    if isinstance(src.get(key), bool):
        dest[key] = src[key]


def trajectory_to_run_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize one ``rl_trajectory_record`` mapping into a digestable run metric dict."""
    ce = _as_map(record.get("checker_evaluation"))
    raw_step = str(record.get("step_name") or "")
    slot_id = _isolate_variant_slot(
        str(record.get("selected_model_id") or ce.get("drafter_model_id") or "unknown").strip(),
        raw_step,
    )
    case_id, role_id, skill_id = parse_step_case_fields(raw_step, VARIANT_STEP_PREFIX)
    traj_status = str(record.get("status") or "blocked").strip()
    agreement = str(
        ce.get("agreement_status")
        or ("agreed" if traj_status in {"reviewed", "committed"} else "blocked")
    ).strip()
    raw_fids = record.get("failure_ids")
    fids = (
        [str(i).strip() for i in raw_fids if str(i).strip()] if isinstance(raw_fids, list) else []
    )
    rate_limited = "rate_limit_exceeded" in fids
    billing_required = "billing_required" in fids
    gate_passed = bool(ce.get("gate_passed", traj_status != "blocked"))
    verdict_valid = agreement in {"agreed", "disagreement_flagged"} and gate_passed
    ok_run = traj_status in {"reviewed", "committed"} and agreement == "agreed"
    status = "ok" if ok_run else "blocked"
    drafter_lat = _num_int(ce.get("drafter_latency_ms"))
    row: dict[str, Any] = {
        "slot_id": slot_id,
        "step_name": raw_step,
        "variant_run": raw_step.startswith(VARIANT_STEP_PREFIX),
        "checker_slot_id": str(ce.get("checker_model_id") or "").strip() or None,
        "case_id": case_id,
        "role_id": role_id,
        "skill_id": skill_id,
        "tool_id": str(record.get("tool_id") or "").strip() or None,
        "input_format_id": str(record.get("input_format_id") or "").strip() or None,
        "output_format_id": str(record.get("output_format_id") or "").strip() or None,
        "status": status,
        "agreement_status": agreement,
        "verdict_valid": verdict_valid,
        "fault_owner": None if ok_run else "drafter",
        "latency_ms": drafter_lat if drafter_lat > 0 else _num_int(record.get("latency_ms")),
        "input_tokens": _num_int(record.get("input_tokens")),
        "output_tokens": _num_int(record.get("output_tokens")),
        "rate_limited": rate_limited,
        "billing_required": billing_required,
        "dead_model": (
            "model_unavailable" in fids
            and "endpoint_unreachable" not in fids
            and not rate_limited
            and not billing_required
        ),
        "transient_error": rate_limited or any(f in _TRANSIENT_TRAJ_IDS for f in fids),
        "failure_reason": trajectory_failure_reason(
            status, agreement, fids, gate_passed and not verdict_valid
        ),
        "timestamp_utc": (
            str(record.get("timestamp_utc") or record.get("recorded_at_utc") or "").strip() or None
        ),
        "reward_signal": _num_float(record.get("reward_signal")),
    }
    row["infra_fault"] = is_infra_fault_metric(row)
    _copy_bool_flag(row, record, "benchmark_passed")
    if is_neutral_reward_metric(row):
        row["reward_signal"] = None
    return row


def _verdict_is_valid(report: Mapping[str, Any], checker: Mapping[str, Any]) -> bool:
    if report.get("deterministic_canary_graded"):
        if "canary_verdict_valid" in report:
            return bool(report["canary_verdict_valid"])
        return not validate_audit_verdict(report.get("normalized_audit_verdict"))
    return checker.get("status") == "ok" and not validate_audit_verdict(checker.get("parsed_json"))


def _checker_infra_active(
    drafter: Mapping[str, Any], checker: Mapping[str, Any], gates: Mapping[str, Any]
) -> str | None:
    if drafter.get("status") != "ok" or (gates and not bool(gates.get("passed", True))):
        return None
    fid = part_failure_id(checker)
    return fid if fid in _CHECKER_INFRA_IDS else None


def _is_transport_fault(part: Mapping[str, Any]) -> bool:
    if not part:
        return False
    fid, has_code = part_failure_id(part), _as_map(part.get("error")).get("status_code") is not None
    return fid in (_CHECKER_INFRA_IDS | {"billing_required"}) or (
        part.get("status") != "ok" and (has_code or fid is not None)
    )


def _classify_fault_owner(
    drafter: Mapping[str, Any], checker: Mapping[str, Any], gates: Mapping[str, Any], agreement: str
) -> str | None:
    """Attribute failure ownership to ``drafter``, ``checker``, ``both``, or ``None``."""
    d_err, c_err = drafter.get("status") != "ok", _is_transport_fault(checker)
    if d_err and c_err:
        return "both"
    if d_err or (gates and not bool(gates.get("passed", True))):
        return "drafter"
    return "checker" if c_err else ("drafter" if agreement == "disagreement_flagged" else None)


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
    return _report_has_failure(report, "billing_required")


extract_failure_reason = classify_specific_failure_reason


def _estimated_cost(
    drafter: Mapping[str, Any], metrics: Mapping[str, Any], traj: Mapping[str, Any]
) -> float:
    for src in (drafter, metrics, traj):
        v = src.get("estimated_cost_usd")
        if isinstance(v, int | float) and not isinstance(v, bool):
            return max(0.0, float(v))
    return 0.0


def _resolve_fault_class_and_reason(
    drafter_err: Mapping[str, Any],
    fault_attr: Mapping[str, Any],
    failure_reason: str | None,
    last_error_reason: str | None,
) -> tuple[str | None, str | None]:
    fc_raw = str(drafter_err.get("fault_class") or fault_attr.get("fault_class") or "").strip()
    if last_error_reason and is_non_chat_endpoint_error(last_error_reason):
        return "SKIPPED_BY_MODALITY", "skipped_by_modality"
    return (fc_raw or None), failure_reason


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
    fault_owner = (
        "checker"
        if infra
        else (None if status == "ok" else _classify_fault_owner(drafter, checker, gates, agreement))
    )
    display_slot = str(job.get("display_slot_id") or job["slot_id"])
    lat_ms = max(0, int(drafter.get("latency_ms") or metrics.get("total_latency_ms") or 0))
    local_load_state, is_cold = resolve_job_local_load_state(job, local_slots=local_slots)
    in_tok = max(0, int(drafter.get("input_tokens") or metrics.get("input_tokens") or 0))
    out_tok = max(0, int(drafter.get("output_tokens") or metrics.get("output_tokens") or 0))
    think_tok = _num_int(drafter.get("thinking_tokens"))
    failure_reason = (
        infra
        if infra
        else None
        if status == "ok" and verdict_ok
        else extract_failure_reason(
            report,
            verdict_valid=verdict_ok,
            rate_limited=rate_limited,
            billing_required=billing_required,
        )
    )
    last_http_status, last_error_reason = extract_http_diagnostics(drafter)
    retry_after, quota_source = extract_rate_limit_metadata(drafter)
    drafter_err, fault_attr = (
        _as_map(drafter.get("error")),
        _as_map(drafter.get("fault_attribution")),
    )
    fc_val, failure_reason = _resolve_fault_class_and_reason(
        drafter_err, fault_attr, failure_reason, last_error_reason
    )
    up_raw = str(drafter.get("upstream_model") or job.get("upstream_model_override") or "").strip()
    metric: dict[str, Any] = {
        "pass_index": int(job["pass_index"]),
        "tested_role": str(job["tested_role"]),
        "slot_id": display_slot,
        "base_slot_id": str(job["slot_id"]),
        "upstream_model": up_raw or None,
        "upstream_model_override": job.get("upstream_model_override"),
        "checker_slot_id": str(job["checker_slot_id"]),
        "case_id": str(case["case_id"]),
        "role_id": case.get("role_id"),
        "skill_id": case.get("skill_id"),
        "tool_id": case.get("tool_id"),
        "input_format_id": case.get("input_format_id"),
        "output_format_id": case.get("output_format_id"),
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
        "thinking_tokens": think_tok,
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
        "timestamp_utc": str(traj.get("timestamp_utc") or report.get("timestamp_utc") or "").strip()
        or None,
        "reward_signal": None if infra else float(traj.get("reward_signal", -1.0)),
        "estimated_cost_usd": _estimated_cost(drafter, metrics, traj),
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
