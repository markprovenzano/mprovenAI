"""Budget guardrail wiring and halted-report assembly for Drafter-Checker loops."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from adapters.budget import CycleBudgetConfig, CycleBudgetTracker, resolve_cycle_budget
from adapters.quota import attach_quota_status
from mprovenAI.harness.runtime_policy import build_trajectory_record, redact_payload_values

from .reports import _write_json_report
from .telemetry_log import append_trajectory_jsonl, validate_and_redact_trajectory


def ensure_budget_tracker(
    budget_tracker: CycleBudgetTracker | None,
    budget_config: CycleBudgetConfig | Mapping[str, Any] | None,
    *,
    harness_id: str,
    harnesses_catalog_path: Path,
) -> CycleBudgetTracker | None:
    """Return ``budget_tracker`` or construct one when explicit ``budget_config`` is supplied."""
    if budget_tracker is not None:
        return budget_tracker
    if budget_config is None:
        return None
    resolved = resolve_cycle_budget(
        harness_id=harness_id,
        budget_config=budget_config,
        harnesses_catalog_path=harnesses_catalog_path,
    )
    return CycleBudgetTracker(resolved)


def _emit_trajectory(
    trajectory: Mapping[str, Any],
    telemetry_callback: Callable[[dict[str, Any]], None] | None,
    trajectory_log_path: Path | str | None,
    trajectory_schema_path: Path | str | None,
) -> str | None:
    if telemetry_callback is not None:
        telemetry_callback(dict(trajectory))
    if trajectory_log_path is None:
        return None
    return append_trajectory_jsonl(
        trajectory_log_path, trajectory, schema_path=trajectory_schema_path
    )


def _finalize_redacted_report(
    report: dict[str, Any], output_path: Path | str | None
) -> dict[str, Any]:
    attach_quota_status(report)
    redacted = dict(redact_payload_values(report, redact_pii=True))
    redacted["saved_output_path"] = _write_json_report(redacted, output_path)
    return redacted


def _halted_role_metrics(
    d_map: Mapping[str, Any], c_map: Mapping[str, Any], usage: Mapping[str, Any]
) -> dict[str, Any]:
    drafter_id = str(d_map.get("model_id") or "").strip() or None
    checker_id = str(c_map.get("model_id") or "").strip() or None
    return {
        "drafter_id": drafter_id,
        "checker_id": checker_id,
        "in_tok": int(d_map.get("input_tokens") or 0) + int(c_map.get("input_tokens") or 0),
        "out_tok": int(d_map.get("output_tokens") or 0) + int(c_map.get("output_tokens") or 0),
        "cost": float(usage.get("estimated_cost_usd") or 0.0),
        "elapsed_ms": int(usage.get("elapsed_ms") or 0),
        "d_lat": int(d_map.get("latency_ms") or 0),
        "c_lat": int(c_map.get("latency_ms") or 0),
        "attempts": max(1, int(usage.get("iterations_used") or 1)),
        "attempted_models": [m for m in (drafter_id, checker_id) if m],
    }


def build_budget_halted_loop_report(  # noqa: PLR0913
    tracker: CycleBudgetTracker,
    *,
    profile: Mapping[str, Any],
    step_name: str,
    goal: Mapping[str, Any] | None,
    routing_summary: Mapping[str, Any],
    drafter: Mapping[str, Any] | None = None,
    checker: Mapping[str, Any] | None = None,
    telemetry_callback: Callable[[dict[str, Any]], None] | None = None,
    trajectory_log_path: Path | str | None = None,
    trajectory_schema_path: Path | str | None = None,
    output_path: Path | str | None = None,
) -> dict[str, Any]:
    """Assemble a clean redacted ``blocked`` report and trajectory when a budget cap halts a run."""
    budget_snap = tracker.snapshot()
    budget_halt = tracker.to_trajectory_budget_halt()
    reason = str(tracker.halt_reason or "budget_cap_reached")
    detail = tracker.halt_detail or f"Cycle halted cleanly ({reason})."
    failure_ids = list(dict.fromkeys(["budget_cap_reached", reason]))
    raw_usage = budget_snap.get("usage")
    usage: Mapping[str, Any] = raw_usage if isinstance(raw_usage, Mapping) else {}
    d_map: Mapping[str, Any] = drafter if isinstance(drafter, Mapping) else {}
    c_map: Mapping[str, Any] = checker if isinstance(checker, Mapping) else {}
    m = _halted_role_metrics(d_map, c_map, usage)

    raw_record = build_trajectory_record(
        profile=profile,
        step_name=step_name,
        phase_before="DRAFT_AND_CHECK",
        phase_after=None,
        status="blocked",
        reward_signal=-0.5,
        goal=goal,
        stages_executed=["budget_guardrail_halt", "emit_telemetry"],
        failure_ids=failure_ids,
        latency_ms=m["elapsed_ms"],
        router_id=routing_summary.get("router_id"),
        selected_model_id=m["drafter_id"],
        estimated_cost_usd=m["cost"],
        input_tokens=m["in_tok"],
        output_tokens=m["out_tok"],
        attempt_count=m["attempts"],
        attempted_models=m["attempted_models"],
        redact_pii=True,
    )
    raw_record["budget_halt"] = budget_halt
    raw_record["checker_evaluation"] = {
        "drafter_model_id": m["drafter_id"],
        "checker_model_id": m["checker_id"],
        "agreement_status": "blocked",
        "gate_passed": False,
        "gate_hit_count": 1,
        "gate_hits": ["budget_guardrails"],
        "drafter_latency_ms": m["d_lat"],
        "checker_latency_ms": m["c_lat"],
        "total_latency_ms": m["elapsed_ms"],
    }
    trajectory = validate_and_redact_trajectory(raw_record, schema_path=trajectory_schema_path)
    logged_path = _emit_trajectory(
        trajectory, telemetry_callback, trajectory_log_path, trajectory_schema_path
    )
    metrics = {
        "input_tokens": m["in_tok"],
        "output_tokens": m["out_tok"],
        "estimated_cost_usd": m["cost"],
        "drafter_latency_ms": m["d_lat"],
        "checker_latency_ms": m["c_lat"],
        "total_latency_ms": m["elapsed_ms"],
        "attempted_models": m["attempted_models"],
    }
    report: dict[str, Any] = {
        "status": "blocked",
        "halted": True,
        "halt_reason": reason,
        "agreement_status": "blocked",
        "agreement_summary": detail,
        "routing": dict(routing_summary),
        "routing_feedback_applied": bool(routing_summary.get("routing_feedback_applied", False)),
        "drafter": dict(d_map)
        if d_map
        else {"status": "halted", "error": {"failure_id": reason, "detail": detail}},
        "mismatch_checker": dict(c_map) if c_map else None,
        "gates": {
            "passed": False,
            "hit_count": 1,
            "hits": [{"gate_id": "budget_guardrails", "detail": detail}],
            "failure_ids": failure_ids,
        },
        "metrics": metrics,
        **{
            k: metrics[k]
            for k in ("input_tokens", "output_tokens", "estimated_cost_usd", "total_latency_ms")
        },
        "budget_guardrails": budget_snap,
        "rl_trajectory_record": trajectory,
        "trajectory_log_path": logged_path,
        "catalogs_mutated": False,
        "saved_output_path": None,
    }
    return _finalize_redacted_report(report, output_path)


def record_role_call_budget(
    tracker: CycleBudgetTracker | None,
    report: Mapping[str, Any],
    *,
    is_retry: bool = False,
) -> None:
    """Record one model-check call's tokens, cost, latency, and outcome on ``tracker``."""
    if tracker is None:
        return
    in_tok = int(report.get("input_tokens") or 0)
    out_tok = int(report.get("output_tokens") or 0)
    cost = float(report.get("estimated_cost_usd") or 0.0)
    latency = int(report.get("latency_ms") or 0)
    tracker.record_call(
        tokens=in_tok + out_tok,
        cost_usd=cost,
        latency_ms=latency,
        succeeded=report.get("status") == "ok",
        is_retry=is_retry,
    )


def attach_tracker_to_report(report: dict[str, Any], tracker: CycleBudgetTracker | None) -> None:
    """Attach budget guardrail snapshot fields onto ``report`` when ``tracker`` is active."""
    if tracker is not None:
        report["budget_guardrails"] = tracker.snapshot()
        report["halted"] = tracker.halted
        report["halt_reason"] = tracker.halt_reason


def finalize_gate_loop_report(  # noqa: PLR0913
    *,
    agreement_status: str,
    agreement_summary: str,
    routing_summary: Mapping[str, Any],
    drafter: Mapping[str, Any],
    checker: Mapping[str, Any] | None,
    gate_summary: Mapping[str, Any],
    metrics: Mapping[str, Any],
    trajectory: Mapping[str, Any],
    telemetry_callback: Callable[[dict[str, Any]], None] | None,
    trajectory_log_path: Path | str | None,
    trajectory_schema_path: Path | str | None,
    active_tracker: CycleBudgetTracker | None,
    include_usage: bool,
    working_usage: Mapping[str, Any] | None,
    output_path: Path | str | None,
) -> dict[str, Any]:
    """Emit trajectory telemetry and return the redacted final gate-loop report."""
    logged_path = _emit_trajectory(
        trajectory, telemetry_callback, trajectory_log_path, trajectory_schema_path
    )
    report: dict[str, Any] = {
        "status": "blocked" if agreement_status == "blocked" else "ok",
        "agreement_status": agreement_status,
        "agreement_summary": agreement_summary,
        "routing": dict(routing_summary),
        "routing_feedback_applied": bool(routing_summary.get("routing_feedback_applied", False)),
        "drafter": drafter,
        "mismatch_checker": checker,
        "gates": gate_summary,
        "metrics": metrics,
        **{
            k: metrics[k]
            for k in ("input_tokens", "output_tokens", "estimated_cost_usd", "total_latency_ms")
        },
        "rl_trajectory_record": trajectory,
        "trajectory_log_path": logged_path,
        "catalogs_mutated": False,
        "saved_output_path": None,
    }
    attach_tracker_to_report(report, active_tracker)
    if include_usage and working_usage is not None:
        report["usage_snapshot"] = dict(working_usage)
    return _finalize_redacted_report(report, output_path)


__all__ = [
    "attach_tracker_to_report",
    "build_budget_halted_loop_report",
    "ensure_budget_tracker",
    "finalize_gate_loop_report",
    "record_role_call_budget",
]
