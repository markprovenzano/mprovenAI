"""Trajectory construction and catalog-weighted reward scoring for Drafter-Checker loops."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.budget import CycleBudgetTracker
from mprovenAI.harness.runtime_policy import build_trajectory_record

from .telemetry_log import collect_loop_failure_ids, validate_and_redact_trajectory


def compute_loop_reward(
    profile: Mapping[str, Any], agreement_status: str, metrics: Mapping[str, Any]
) -> float:
    """Compute a catalog-weighted scalar reward signal from agreement, cost, and latency."""
    rl_tuning = profile.get("rl_tuning")
    raw_w = rl_tuning.get("reward_weights") if isinstance(rl_tuning, Mapping) else None
    w: Mapping[str, Any] = raw_w if isinstance(raw_w, Mapping) else {}
    gate_pass = float(w.get("gate_pass_bonus", 1.0))
    if agreement_status == "agreed":
        base = gate_pass
    elif agreement_status == "disagreement_flagged":
        base = gate_pass + float(w.get("escalation_penalty", -0.5))
    else:
        base = float(w.get("block_penalty", -1.0))
    cost_term = float(w.get("cost_penalty_weight", -0.1)) * float(
        metrics.get("estimated_cost_usd", 0.0)
    )
    lat_s = min(float(metrics.get("total_latency_ms", 0)) / 1000.0, 60.0) / 60.0
    return round(base + cost_term + float(w.get("latency_penalty_weight", -0.02)) * lat_s, 6)


def build_gate_loop_trajectory(  # noqa: PLR0913
    *,
    profile: Mapping[str, Any],
    step_name: str,
    goal: Mapping[str, Any] | None,
    drafter: Mapping[str, Any],
    checker: Mapping[str, Any] | None,
    agreement_status: str,
    gate_summary: Mapping[str, Any],
    metrics: Mapping[str, Any],
    routing_summary: Mapping[str, Any],
    trajectory_schema_path: Path | str | None = None,
    budget_tracker: CycleBudgetTracker | None = None,
) -> dict[str, Any]:
    """Build, redact, and schema-validate one ``rl_trajectory_record`` payload."""
    traj_status = "blocked" if agreement_status == "blocked" else "reviewed"
    failure_ids = collect_loop_failure_ids(drafter, checker, gate_summary)
    reward_signal = compute_loop_reward(profile, agreement_status, metrics)
    drafter_id = str(drafter.get("model_id", "")).strip() or None
    checker_id = (
        str(checker.get("model_id", "")).strip() or None if isinstance(checker, Mapping) else None
    )
    raw_tier = drafter.get("delegation_tier")
    clean_tier = raw_tier.strip() if isinstance(raw_tier, str) and raw_tier.strip() else None
    record = build_trajectory_record(
        profile=profile,
        step_name=step_name,
        phase_before="DRAFT_AND_CHECK",
        phase_after="REVIEWED" if traj_status == "reviewed" else None,
        status=traj_status,
        reward_signal=reward_signal,
        goal=goal,
        stages_executed=["draft", "mismatch_check", "deterministic_gates", "emit_telemetry"],
        failure_ids=failure_ids,
        latency_ms=int(metrics["total_latency_ms"]),
        router_id=routing_summary.get("router_id"),
        selected_model_id=drafter_id,
        selected_delegation_tier=clean_tier,
        estimated_cost_usd=float(metrics["estimated_cost_usd"]),
        input_tokens=int(metrics["input_tokens"]),
        output_tokens=int(metrics["output_tokens"]),
        attempt_count=max(1, len(metrics["attempted_models"])),
        attempted_models=metrics["attempted_models"],
        redact_pii=True,
    )
    gate_hit_ids = [
        str(item["gate_id"])
        for item in gate_summary.get("hits", [])
        if isinstance(item, Mapping) and str(item.get("gate_id", "")).strip()
    ]
    record["checker_evaluation"] = {
        "drafter_model_id": drafter_id,
        "checker_model_id": checker_id,
        "agreement_status": agreement_status,
        "gate_passed": bool(gate_summary.get("passed", False)),
        "gate_hit_count": int(gate_summary.get("hit_count", 0)),
        "gate_hits": gate_hit_ids,
        **{
            k: int(metrics[k])
            for k in ("drafter_latency_ms", "checker_latency_ms", "total_latency_ms")
        },
    }
    if budget_tracker is not None:
        record["budget_halt"] = budget_tracker.to_trajectory_budget_halt()
    return validate_and_redact_trajectory(record, schema_path=trajectory_schema_path)


__all__ = [
    "build_gate_loop_trajectory",
    "compute_loop_reward",
]
