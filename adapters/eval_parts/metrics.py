"""Per-run metric extraction for Drafter-Checker-Gate eval sweep results."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.model_check_parts.verdict import validate_audit_verdict

RATE_LIMIT_STATUS_CODE = 429


def _num_int(value: Any) -> int:
    return (
        max(0, int(value)) if isinstance(value, int | float) and not isinstance(value, bool) else 0
    )


def _num_float(value: Any) -> float:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def _parse_step_case_fields(step_name: str) -> tuple[str, str | None, str | None]:
    clean = step_name.strip() or "trajectory_step"
    if clean.startswith("eval_role_") and len(clean) > len("eval_role_"):
        role_id = clean[len("eval_role_") :]
        return f"role:{role_id}", role_id, None
    if clean.startswith("eval_skill_") and len(clean) > len("eval_skill_"):
        skill_id = clean[len("eval_skill_") :].replace("_", "-")
        return f"skill:{skill_id}", None, skill_id
    return clean, None, None


def _trajectory_failure_reason(
    status: str, agreement: str, rate_limited: bool, failure_ids: Sequence[str], ok_gate: bool
) -> str | None:
    if status == "ok":
        return None
    if rate_limited:
        return "rate_limit_exceeded"
    if failure_ids:
        return str(failure_ids[0])
    if agreement == "disagreement_flagged":
        return "disagreement_flagged"
    return "audit_verdict_invalid" if ok_gate else "blocked"


def trajectory_to_run_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize one ``rl_trajectory_record`` mapping into a digestable run metric dict."""
    ce = _as_map(record.get("checker_evaluation"))
    slot_id = str(
        record.get("selected_model_id") or ce.get("drafter_model_id") or "unknown"
    ).strip()
    case_id, role_id, skill_id = _parse_step_case_fields(str(record.get("step_name") or ""))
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
    gate_passed = bool(ce.get("gate_passed", traj_status != "blocked"))
    verdict_valid = agreement in {"agreed", "disagreement_flagged"} and gate_passed
    ok_run = traj_status in {"reviewed", "committed"} and agreement == "agreed"
    status = "ok" if ok_run else "blocked"
    drafter_lat = _num_int(ce.get("drafter_latency_ms"))
    return {
        "slot_id": slot_id,
        "checker_slot_id": str(ce.get("checker_model_id") or "").strip() or None,
        "case_id": case_id,
        "role_id": role_id,
        "skill_id": skill_id,
        "status": status,
        "agreement_status": agreement,
        "verdict_valid": verdict_valid,
        "latency_ms": drafter_lat if drafter_lat > 0 else _num_int(record.get("latency_ms")),
        "input_tokens": _num_int(record.get("input_tokens")),
        "output_tokens": _num_int(record.get("output_tokens")),
        "rate_limited": rate_limited,
        "failure_reason": _trajectory_failure_reason(
            status, agreement, rate_limited, fids, gate_passed and not verdict_valid
        ),
        "reward_signal": _num_float(record.get("reward_signal")),
    }


def is_rate_limited_report(report: Mapping[str, Any]) -> bool:
    """Return True when drafter, checker, or trajectory signals HTTP 429 or rate limiting."""
    for part in (report.get("drafter"), report.get("mismatch_checker")):
        err = part.get("error") if isinstance(part, Mapping) else None
        if isinstance(err, Mapping) and (
            err.get("status_code") == RATE_LIMIT_STATUS_CODE
            or str(err.get("failure_id") or "").strip() == "rate_limit_exceeded"
        ):
            return True
    traj = report.get("rl_trajectory_record")
    fids = traj.get("failure_ids") if isinstance(traj, Mapping) else None
    return isinstance(fids, list) and "rate_limit_exceeded" in fids


def extract_failure_reason(
    report: Mapping[str, Any], *, verdict_valid: bool, rate_limited: bool
) -> str | None:
    """Extract the clearest compact failure reason from a gate-loop run report."""
    if rate_limited:
        return "rate_limit_exceeded"
    for part in (report.get("drafter"), report.get("mismatch_checker")):
        err = part.get("error") if isinstance(part, Mapping) else None
        if isinstance(err, Mapping) and str(err.get("failure_id") or "").strip():
            return str(err["failure_id"]).strip()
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


def extract_run_metric(job: Mapping[str, Any], report: Mapping[str, Any]) -> dict[str, Any]:
    """Build one compact per-run metric record from a gate-loop ``report``."""
    case = _as_map(job.get("case"))
    drafter = _as_map(report.get("drafter"))
    checker = _as_map(report.get("mismatch_checker"))
    metrics = _as_map(report.get("metrics"))
    traj = _as_map(report.get("rl_trajectory_record"))
    verdict_ok = (
        checker.get("status") == "ok"
        and len(validate_audit_verdict(checker.get("parsed_json"))) == 0
    )
    rate_limited = is_rate_limited_report(report)
    agreement = str(report.get("agreement_status") or "blocked").strip()
    status = "ok" if report.get("status") == "ok" and agreement == "agreed" else "blocked"
    lat_ms = max(0, int(drafter.get("latency_ms") or metrics.get("total_latency_ms") or 0))
    in_tok = max(0, int(drafter.get("input_tokens") or metrics.get("input_tokens") or 0))
    out_tok = max(0, int(drafter.get("output_tokens") or metrics.get("output_tokens") or 0))
    return {
        "pass_index": int(job["pass_index"]),
        "tested_role": str(job["tested_role"]),
        "slot_id": str(job["slot_id"]),
        "checker_slot_id": str(job["checker_slot_id"]),
        "case_id": str(case["case_id"]),
        "role_id": case.get("role_id"),
        "skill_id": case.get("skill_id"),
        "status": status,
        "agreement_status": agreement,
        "verdict_valid": verdict_ok,
        "latency_ms": lat_ms,
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "rate_limited": rate_limited,
        "failure_reason": None
        if status == "ok" and verdict_ok
        else extract_failure_reason(report, verdict_valid=verdict_ok, rate_limited=rate_limited),
        "reward_signal": float(traj.get("reward_signal", -1.0)),
    }
