"""Per-run metric extraction for Drafter-Checker-Gate eval sweep results."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.model_check_parts.verdict import validate_audit_verdict

from .quarantine import is_dead_model_error, is_transient_error

RATE_LIMIT_STATUS_CODE = 429
BILLING_REQUIRED_STATUS_CODE = 402
VARIANT_STEP_PREFIX = "eval_variant_"
_TRANSPORT_FAILURE_IDS: frozenset[str] = frozenset(
    {"rate_limit_exceeded", "billing_required", "model_unavailable", "provider_timeout"}
)
_CHECKER_INFRA_IDS = frozenset({"model_unavailable", "provider_timeout", "rate_limit_exceeded"})


def _num_int(value: Any) -> int:
    return (
        max(0, int(value)) if isinstance(value, int | float) and not isinstance(value, bool) else 0
    )


def _num_float(value: Any) -> float:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def _response_passed(run: Mapping[str, Any]) -> bool:
    if "benchmark_passed" in run:
        return bool(run.get("benchmark_passed"))
    return (
        str(run.get("status") or "") == "ok" and str(run.get("agreement_status") or "") == "agreed"
    )


def _positive_latency(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return int(value) if int(value) > 0 else None


def passing_latency_ms(run: Mapping[str, Any]) -> int | None:
    """Return latency for one passing response, omitting failed and zero-ms stubs."""
    if run.get("checker_infra") or not _response_passed(run):
        return None
    return _positive_latency(run.get("latency_ms"))


def variant_step_name(step_name: str) -> str:
    """Prefix a sweep step so variant trajectories stay distinct from the base slot."""
    clean = step_name.strip() or "trajectory_step"
    return clean if clean.startswith(VARIANT_STEP_PREFIX) else f"{VARIANT_STEP_PREFIX}{clean}"


def _case_step_name(step_name: str) -> str:
    """Strip the variant prefix so case, role, and skill ids still parse."""
    return step_name.removeprefix(VARIANT_STEP_PREFIX)


def _isolate_variant_slot(slot_id: str, step_name: str) -> str:
    """Keep variant samples off the base slot id used for empirical pass_rate."""
    return (
        f"{slot_id}[eval_variant]"
        if step_name.startswith(VARIANT_STEP_PREFIX) and slot_id
        else slot_id
    )


def _parse_step_case_fields(step_name: str) -> tuple[str, str | None, str | None]:
    clean = step_name.strip() or "trajectory_step"
    if clean.startswith("eval_role_") and len(clean) > len("eval_role_"):
        return f"role:{clean[10:]}", clean[10:], None
    if clean.startswith("eval_skill_") and len(clean) > len("eval_skill_"):
        skill_id = clean[11:].replace("_", "-")
        return f"skill:{skill_id}", None, skill_id
    return clean, None, None


def _trajectory_failure_reason(
    status: str, agreement: str, failure_ids: Sequence[str], ok_gate: bool
) -> str | None:
    if status == "ok":
        return None
    if "billing_required" in failure_ids:
        return "billing_required"
    if "rate_limit_exceeded" in failure_ids:
        return "rate_limit_exceeded"
    if failure_ids:
        return str(failure_ids[0])
    if agreement == "disagreement_flagged":
        return "disagreement_flagged"
    return "audit_verdict_invalid" if ok_gate else "blocked"


def trajectory_to_run_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize one ``rl_trajectory_record`` mapping into a digestable run metric dict."""
    ce = _as_map(record.get("checker_evaluation"))
    raw_step = str(record.get("step_name") or "")
    slot_id = _isolate_variant_slot(
        str(record.get("selected_model_id") or ce.get("drafter_model_id") or "unknown").strip(),
        raw_step,
    )
    case_id, role_id, skill_id = _parse_step_case_fields(_case_step_name(raw_step))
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
    return {
        "slot_id": slot_id,
        "step_name": raw_step,
        "variant_run": raw_step.startswith(VARIANT_STEP_PREFIX),
        "checker_slot_id": str(ce.get("checker_model_id") or "").strip() or None,
        "case_id": case_id,
        "role_id": role_id,
        "skill_id": skill_id,
        "status": status,
        "agreement_status": agreement,
        "verdict_valid": verdict_valid,
        "fault_owner": None if ok_run else "drafter",
        "latency_ms": drafter_lat if drafter_lat > 0 else _num_int(record.get("latency_ms")),
        "input_tokens": _num_int(record.get("input_tokens")),
        "output_tokens": _num_int(record.get("output_tokens")),
        "rate_limited": rate_limited,
        "billing_required": billing_required,
        "dead_model": "model_unavailable" in fids and not rate_limited and not billing_required,
        "transient_error": rate_limited or "provider_timeout" in fids,
        "failure_reason": _trajectory_failure_reason(
            status,
            agreement,
            fids,
            gate_passed and not verdict_valid,
        ),
        "reward_signal": _num_float(record.get("reward_signal")),
    }


def _part_failure_id(part: Any) -> str | None:
    if not isinstance(part, Mapping):
        return None
    err = part.get("error")
    if isinstance(err, Mapping):
        code = err.get("status_code")
        if code == BILLING_REQUIRED_STATUS_CODE:
            return "billing_required"
        if code == RATE_LIMIT_STATUS_CODE:
            return "rate_limit_exceeded"
        raw_fid = str(err.get("failure_id") or "").strip()
        if raw_fid:
            return raw_fid
        if code is not None:
            return "model_unavailable"
    return "model_unavailable" if part.get("status") == "error" else None


def _checker_infra_id(checker: Mapping[str, Any]) -> str | None:
    """Return the checker infrastructure failure id when the checker itself faulted."""
    failure_id = _part_failure_id(checker)
    if failure_id in _CHECKER_INFRA_IDS:
        return failure_id
    return None


def _is_transport_fault(part: Mapping[str, Any]) -> bool:
    if not part:
        return False
    fid = _part_failure_id(part)
    if fid in _TRANSPORT_FAILURE_IDS:
        return True
    err = part.get("error")
    has_code = isinstance(err, Mapping) and err.get("status_code") is not None
    return part.get("status") != "ok" and (has_code or fid is not None)


def _classify_fault_owner(
    drafter: Mapping[str, Any],
    checker: Mapping[str, Any],
    gates: Mapping[str, Any],
    agreement: str,
) -> str | None:
    """Attribute failure ownership to ``drafter``, ``checker``, ``both``, or ``None``."""
    drafter_err = drafter.get("status") != "ok"
    checker_err = _is_transport_fault(checker)
    if drafter_err and checker_err:
        return "both"
    if drafter_err:
        return "drafter"
    if gates and not bool(gates.get("passed", True)):
        return "drafter"
    if checker_err:
        return "checker"
    if agreement == "disagreement_flagged":
        return "drafter"
    return None


def _report_has_failure(report: Mapping[str, Any], target_fid: str) -> bool:
    for part in (report.get("drafter"), report.get("mismatch_checker")):
        if _part_failure_id(part) == target_fid:
            return True
    traj = report.get("rl_trajectory_record")
    fids = traj.get("failure_ids") if isinstance(traj, Mapping) else None
    return isinstance(fids, list) and target_fid in fids


def is_rate_limited_report(report: Mapping[str, Any]) -> bool:
    """Return True when drafter, checker, or trajectory signals HTTP 429 or rate limiting."""
    return _report_has_failure(report, "rate_limit_exceeded")


def is_billing_required_report(report: Mapping[str, Any]) -> bool:
    """Return True when drafter, checker, or trajectory signals HTTP 402 billing required."""
    return _report_has_failure(report, "billing_required")


def extract_failure_reason(
    report: Mapping[str, Any],
    *,
    verdict_valid: bool,
    rate_limited: bool,
    billing_required: bool = False,
) -> str | None:
    """Extract the clearest compact failure reason from a gate-loop run report."""
    if billing_required:
        return "billing_required"
    if rate_limited:
        return "rate_limit_exceeded"
    for part in (report.get("drafter"), report.get("mismatch_checker")):
        if fid := _part_failure_id(part):
            return fid
    gates = report.get("gates")
    if isinstance(gates, Mapping) and not bool(gates.get("passed", True)):
        fids = gates.get("failure_ids")
        return str(fids[0]).strip() if isinstance(fids, list) and fids else "deterministic_gate"
    if not verdict_valid:
        return "audit_verdict_invalid"
    agreement = str(report.get("agreement_status") or "").strip()
    return agreement if agreement in {"disagreement_flagged", "blocked"} else None


def _as_map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _estimated_cost(
    drafter: Mapping[str, Any], metrics: Mapping[str, Any], traj: Mapping[str, Any]
) -> float:
    for source in (drafter, metrics, traj):
        value = source.get("estimated_cost_usd")
        if isinstance(value, int | float) and not isinstance(value, bool):
            return max(0.0, float(value))
    return 0.0


def _checker_infra_active(
    drafter: Mapping[str, Any], checker: Mapping[str, Any], gates: Mapping[str, Any]
) -> str | None:
    """Return the checker infra id when the drafter output itself is evaluable."""
    if drafter.get("status") != "ok":
        return None
    if gates and not bool(gates.get("passed", True)):
        return None
    return _checker_infra_id(checker)


def extract_run_metric(job: Mapping[str, Any], report: Mapping[str, Any]) -> dict[str, Any]:
    """Build one compact per-run metric record from a gate-loop ``report``."""
    case = _as_map(job.get("case"))
    drafter = _as_map(report.get("drafter"))
    checker = _as_map(report.get("mismatch_checker"))
    gates = _as_map(report.get("gates"))
    metrics = _as_map(report.get("metrics"))
    traj = _as_map(report.get("rl_trajectory_record"))
    verdict_ok = (
        checker.get("status") == "ok"
        and len(validate_audit_verdict(checker.get("parsed_json"))) == 0
    )
    rate_limited = is_rate_limited_report(report)
    billing_required = is_billing_required_report(report)
    agreement = str(report.get("agreement_status") or "blocked").strip()
    status = "ok" if report.get("status") == "ok" and agreement == "agreed" else "blocked"
    infra = _checker_infra_active(drafter, checker, gates)
    fault_owner = (
        "checker"
        if infra
        else None
        if status == "ok"
        else _classify_fault_owner(drafter, checker, gates, agreement)
    )
    display_slot = str(job.get("display_slot_id") or job["slot_id"])
    lat_ms = max(0, int(drafter.get("latency_ms") or metrics.get("total_latency_ms") or 0))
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
    reward = None if infra else float(traj.get("reward_signal", -1.0))
    return {
        "pass_index": int(job["pass_index"]),
        "tested_role": str(job["tested_role"]),
        "slot_id": display_slot,
        "base_slot_id": str(job["slot_id"]),
        "upstream_model_override": job.get("upstream_model_override"),
        "checker_slot_id": str(job["checker_slot_id"]),
        "case_id": str(case["case_id"]),
        "role_id": case.get("role_id"),
        "skill_id": case.get("skill_id"),
        "status": status,
        "agreement_status": agreement,
        "verdict_valid": verdict_ok,
        "fault_owner": fault_owner,
        "latency_ms": lat_ms,
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "thinking_tokens": think_tok,
        "rate_limited": rate_limited,
        "billing_required": billing_required,
        "dead_model": is_dead_model_error(drafter),
        "transient_error": is_transient_error(drafter),
        "checker_infra": bool(infra),
        "failure_reason": failure_reason,
        "reward_signal": reward,
        "estimated_cost_usd": _estimated_cost(drafter, metrics, traj),
    }
