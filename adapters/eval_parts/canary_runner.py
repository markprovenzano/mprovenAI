"""Per-job retry isolation and direct deterministic reviewer-canary execution."""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from typing import Any

from adapters.budget import CycleBudgetConfig, CycleBudgetTracker
from adapters.model_check_parts.evaluation import evaluate_drafter_checker_gates
from adapters.model_check_parts.gate_loop import _resolve_loop_harness_profile
from adapters.model_check_parts.runner import run_model_check
from adapters.model_check_parts.telemetry_log import append_trajectory_jsonl
from adapters.model_check_parts.trajectory_builder import build_gate_loop_trajectory

from .canary_eval import (
    extract_base_case_id,
    grade_reviewer_canary_response,
    is_completed_canary_run,
    summarize_skill_lift_telemetry,
)
from .infra_faults import is_budget_exempt_infra_fault
from .job_guards import enrich_trajectory_for_case

PER_JOB_HALT_CONDITIONS: frozenset[str] = frozenset({"latency_cap_reached", "retry_cap_reached"})


def build_job_budget_tracker(
    sweep_tracker: CycleBudgetTracker | None,
) -> CycleBudgetTracker | None:
    """Create a fresh per-job tracker isolating ``max_retries`` from sibling sweep jobs."""
    if sweep_tracker is None:
        return None
    cfg = sweep_tracker.config
    return CycleBudgetTracker(
        CycleBudgetConfig(
            policy_id=cfg.policy_id,
            max_retries=cfg.max_retries,
            halt_conditions=("retry_cap_reached",) if cfg.max_retries is not None else (),
        )
    )


def rollup_job_budget(
    sweep_tracker: CycleBudgetTracker | None,
    job_tracker: CycleBudgetTracker | None,
    metric: Mapping[str, Any],
) -> None:
    """Roll one completed job's usage onto ``sweep_tracker`` without infra-fault halts."""
    if sweep_tracker is None:
        return
    raw_usage = job_tracker.snapshot().get("usage") if job_tracker is not None else None
    usage: Mapping[str, Any] = raw_usage if isinstance(raw_usage, Mapping) else {}
    used_job = int(usage.get("iterations_used") or 0) > 0
    tokens = (
        int(usage.get("total_tokens_used") or 0)
        if used_job
        else int(metric.get("input_tokens") or 0) + int(metric.get("output_tokens") or 0)
    )
    cost = (
        float(usage.get("estimated_cost_usd") or 0.0)
        if used_job
        else float(metric.get("estimated_cost_usd") or 0.0)
    )
    latency = max(
        int(usage.get("max_observed_latency_ms") or 0) if used_job else 0,
        int(metric.get("latency_ms") or 0),
    )
    is_cooling_skip = bool(metric.get("skipped_pool_cooling")) or (
        str(metric.get("failure_reason") or "").strip() == "skipped_pool_cooling"
    )
    transport_ok = (
        metric.get("status") == "ok"
        or is_budget_exempt_infra_fault(metric)
        or (bool(metric.get("deterministic_canary_graded")) and is_completed_canary_run(metric))
    )
    sweep_tracker.record_call(
        tokens=tokens,
        cost_usd=cost,
        latency_ms=latency,
        succeeded=transport_ok,
        is_retry=False,
        count_iteration=not is_cooling_skip,
    )


def _model_check_overrides(overrides: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(overrides, Mapping):
        return {}
    mapping = (
        ("endpoint_url", "endpoint_url_override"),
        ("upstream_model", "upstream_model_override"),
        ("secret_ref", "secret_ref_override"),
        ("max_output_tokens", "max_output_tokens_override"),
    )
    return {dst: overrides[src] for src, dst in mapping if overrides.get(src) is not None}


def run_reviewer_canary_job(  # noqa: PLR0913
    case: Mapping[str, Any],
    *,
    slot_id: str,
    step_name: str,
    drafter_overrides: Mapping[str, Any] | None,
    shared_loop_kwargs: Mapping[str, Any],
    job_tracker: CycleBudgetTracker | None = None,
) -> dict[str, Any]:
    """Execute one reviewer canary with one model call and deterministic local grading."""
    model_report = run_model_check(
        slot_id,
        str(case["prompt"]),
        str(case.get("input_text") or ""),
        role="mismatch_checker",
        models_catalog=shared_loop_kwargs.get("models_catalog"),
        secrets_catalog=shared_loop_kwargs.get("secrets_catalog"),
        model_capabilities=shared_loop_kwargs.get("model_capabilities"),
        onboarding_profiles=shared_loop_kwargs.get("onboarding_profiles"),
        secret_resolver=shared_loop_kwargs.get("secret_resolver"),
        expect_json=True,
        http_transport=shared_loop_kwargs.get("http_transport"),
        probe_transport=shared_loop_kwargs.get("probe_transport"),
        usage_snapshot=shared_loop_kwargs.get("usage_snapshot"),
        budget_tracker=job_tracker,
        **_model_check_overrides(drafter_overrides),
    )
    transport_ok = model_report.get("status") == "ok"
    grade = grade_reviewer_canary_response(case, str(model_report.get("output_text") or ""))
    if not transport_ok:
        agreement, status = "blocked", "blocked"
    elif grade["passed"]:
        agreement, status = "agreed", "ok"
    else:
        agreement = "disagreement_flagged" if grade["observed_verdict"] != "unparsed" else "blocked"
        status = "ok" if agreement == "disagreement_flagged" else "blocked"
    gate_summary = evaluate_drafter_checker_gates(
        model_report, None, expect_step_decision=False, enforce_positive_framing=False
    )
    lat_ms = int(model_report.get("latency_ms") or 0)
    metrics = {
        "input_tokens": int(model_report.get("input_tokens") or 0),
        "output_tokens": int(model_report.get("output_tokens") or 0),
        "estimated_cost_usd": float(model_report.get("estimated_cost_usd") or 0.0),
        "drafter_latency_ms": lat_ms,
        "checker_latency_ms": 0,
        "total_latency_ms": lat_ms,
        "attempted_models": [slot_id],
    }
    profile = _resolve_loop_harness_profile(str(shared_loop_kwargs.get("harness_id") or "dev"))
    trajectory = build_gate_loop_trajectory(
        profile=profile,
        step_name=step_name,
        goal={"complexity": "standard"},
        drafter=model_report,
        checker=None,
        agreement_status=agreement,
        gate_summary=gate_summary,
        metrics=metrics,
        routing_summary={"router_id": "deterministic_canary_grader"},
        budget_tracker=job_tracker,
    )
    return {
        "status": status,
        "agreement_status": agreement,
        "deterministic_canary_graded": True,
        "drafter": model_report,
        "mismatch_checker": None,
        "gates": gate_summary,
        "metrics": metrics,
        "rl_trajectory_record": trajectory,
        "catalogs_mutated": False,
    }


def _build_pair_meta(
    case: Mapping[str, Any],
    metric: Mapping[str, Any],
    binding: Mapping[str, Any] | None,
    matched_ids: set[str],
) -> dict[str, Any]:
    base_id = extract_base_case_id(metric) or extract_base_case_id(case)
    pair_meta: dict[str, Any] = {
        "base_case_id": base_id,
        "pair_completed": bool(base_id and base_id in matched_ids),
    }
    if not isinstance(binding, Mapping):
        return pair_meta
    prefix = (
        "skill_assisted" if str(metric.get("canary_mode") or "") == "skill_assisted" else "baseline"
    )
    pair_meta.update(
        {
            "skill_lift_delta": binding.get("skill_lift_delta"),
            "incomplete_pair_rate": binding.get("incomplete_pair_rate"),
            "balanced_score": binding.get(f"{prefix}_balanced_score"),
            "false_positive_rate": binding.get(f"{prefix}_false_positive_rate"),
            "latency_delta_ms": binding.get("latency_delta_ms"),
            "token_delta": binding.get("token_delta"),
        }
    )
    return pair_meta


def flush_canary_trajectories(
    pending: Sequence[tuple[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any]]],
    runs: Sequence[Mapping[str, Any]],
    *,
    ctx: Mapping[str, Any],
    log_lock: threading.Lock,
) -> None:
    """Flush buffered canary traces enriched with matched-pair skill-lift telemetry."""
    log_path = ctx.get("trajectory_log_path")
    if log_path is None or not pending:
        return
    div = ctx.get("panel_provider_diversity")
    div_map = div if isinstance(div, Mapping) else None
    lift = summarize_skill_lift_telemetry(runs, panel_provider_diversity=div_map)
    by_slot = {
        str(b.get("slot_id") or ""): b
        for b in lift.get("recommended_skill_bindings") or ()
        if isinstance(b, Mapping)
    }
    matched_by_slot: dict[str, set[str]] = {}
    for prof in lift.get("profiles") or ():
        if isinstance(prof, Mapping):
            matched_by_slot.setdefault(str(prof.get("slot_id") or ""), set()).update(
                str(cid) for cid in (prof.get("matched_case_ids") or ())
            )
    for traj, case, metric in pending:
        sid = str(metric.get("slot_id") or "")
        pair_meta = _build_pair_meta(
            case, metric, by_slot.get(sid), matched_by_slot.get(sid, set())
        )
        enriched = enrich_trajectory_for_case(
            traj, case, metric, pair_meta=pair_meta, panel_provider_diversity=div_map
        )
        with log_lock:
            append_trajectory_jsonl(log_path, enriched, catalogs_dir=ctx.get("catalogs_dir"))


def job_uses_local_slot(
    active: Mapping[str, Any],
    slot_id: str,
    checker_id: str,
    ctx: Mapping[str, Any],
) -> bool:
    """Return True when executing ``active`` invokes a local GPU/CPU slot."""
    case = active["case"]
    is_direct_canary = case.get("kind") == "reviewer_canary" and not ctx.get(
        "custom_gate_loop_runner"
    )
    local_slots = ctx.get("local_slot_set") or set()
    return slot_id in local_slots or (not is_direct_canary and checker_id in local_slots)


def invoke_sweep_job_call(  # noqa: PLR0913
    active: Mapping[str, Any],
    *,
    slot_id: str,
    checker_id: str,
    d_ovr: Mapping[str, Any] | None,
    c_ovr: Mapping[str, Any] | None,
    eff_step: str,
    ctx: Mapping[str, Any],
    job_tracker: CycleBudgetTracker | None,
    local_lock: threading.Lock | None,
    accepts_tracker: bool,
) -> dict[str, Any]:
    """Invoke either the direct deterministic canary runner or the Drafter-Checker gate loop."""
    case = active["case"]
    is_direct_canary = case.get("kind") == "reviewer_canary" and not ctx.get(
        "custom_gate_loop_runner"
    )
    uses_local = job_uses_local_slot(active, slot_id, checker_id, ctx)

    def _run() -> dict[str, Any]:
        if is_direct_canary:
            return run_reviewer_canary_job(
                case,
                slot_id=slot_id,
                step_name=eff_step,
                drafter_overrides=d_ovr,
                shared_loop_kwargs=ctx["shared_loop_kwargs"],
                job_tracker=job_tracker,
            )
        goal: dict[str, Any] = {"complexity": "standard"}
        if case.get("delegation_tier"):
            goal["delegation_tier"] = str(case["delegation_tier"])
        kw: dict[str, Any] = {
            **ctx["shared_loop_kwargs"],
            "drafter_slot_id": slot_id,
            "checker_slot_id": checker_id,
            "checker_prompt": str(case["checker_prompt"]),
            "step_name": eff_step,
            "expect_step_decision": bool(case.get("expect_step_decision")),
            "goal": goal,
            "drafter_overrides": d_ovr,
            "checker_overrides": c_ovr,
            "expect_audit_verdict": True,
            "auto_probe": False,
        }
        if job_tracker is not None and accepts_tracker:
            kw["budget_tracker"] = job_tracker
        return dict(ctx["gate_loop_runner"](str(case["prompt"]), str(case["input_text"]), **kw))

    if uses_local and local_lock is not None:
        with local_lock:
            return _run()
    return _run()


def group_local_jobs_by_model(
    jobs: Sequence[Mapping[str, Any]],
    *,
    local_slots: set[str],
    resolved_local: Mapping[str, str] | None = None,
    slot_upstreams: Mapping[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition jobs into concurrent cloud jobs and VRAM-grouped local jobs."""
    resolved, upstreams = resolved_local or {}, slot_upstreams or {}
    cloud_jobs: list[dict[str, Any]] = []
    local_buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for raw in jobs:
        job = dict(raw)
        sid, cid = str(job.get("slot_id") or ""), str(job.get("checker_slot_id") or "")
        case = job.get("case")
        is_canary = isinstance(case, Mapping) and case.get("kind") == "reviewer_canary"
        if sid in local_slots or (not is_canary and cid in local_slots):
            local_sid = sid if sid in local_slots else cid
            ovr = str(job.get("upstream_model_override") or "").strip() if local_sid == sid else ""
            up = ovr or str(resolved.get(local_sid) or upstreams.get(local_sid) or "").strip()
            local_buckets.setdefault((local_sid, up), []).append(job)
        else:
            cloud_jobs.append(job)
    grouped_local = [item for key in sorted(local_buckets) for item in local_buckets[key]]
    return cloud_jobs, grouped_local


__all__ = [
    "PER_JOB_HALT_CONDITIONS",
    "build_job_budget_tracker",
    "flush_canary_trajectories",
    "group_local_jobs_by_model",
    "invoke_sweep_job_call",
    "job_uses_local_slot",
    "rollup_job_budget",
    "run_reviewer_canary_job",
]
