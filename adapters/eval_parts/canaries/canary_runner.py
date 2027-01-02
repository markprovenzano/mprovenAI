"""Direct reviewer canary execution and structured AuditVerdict recovery."""

from __future__ import annotations

import inspect
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from adapters.budget import CycleBudgetConfig, CycleBudgetTracker, resolve_cycle_budget
from adapters.eval_parts.canaries.canary_cases import canary_system_instruction
from adapters.eval_parts.canaries.canary_eval import (
    extract_base_case_id,
    grade_reviewer_canary_response,
    summarize_skill_lift_telemetry,
)
from adapters.eval_parts.execution.job_guards import (
    PER_JOB_HALT_CONDITIONS,
    build_job_budget_tracker,
    enrich_trajectory_for_case,
    rollup_job_budget,
)
from adapters.eval_parts.scheduling.local_schedule import group_local_jobs_by_model
from adapters.model_check_parts.evaluation import evaluate_drafter_checker_gates
from adapters.model_check_parts.gate_loop import _resolve_loop_harness_profile
from adapters.model_check_parts.runner import run_model_check
from adapters.model_check_parts.telemetry import append_trajectory_jsonl, build_gate_loop_trajectory
from adapters.model_check_parts.verdict import (
    extract_structured_verdict_json,
    normalize_canary_audit_verdict,
)


def _model_check_overrides(overrides: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(overrides, Mapping):
        return {}
    mapping = (
        ("endpoint_url", "endpoint_url_override"),
        ("upstream_model", "upstream_model_override"),
        ("secret_ref", "secret_ref_override"),
        ("max_output_tokens", "max_output_tokens_override"),
        ("timeout_seconds", "timeout_seconds_override"),
    )
    return {dst: overrides[src] for src, dst in mapping if overrides.get(src) is not None}


def _recover_canary_parsed_json(model_report: dict[str, Any]) -> dict[str, Any] | None:
    """Extract structured verdict JSON from ``model_report`` when prose wrapped the object."""
    if isinstance(parsed := model_report.get("parsed_json"), Mapping):
        return dict(parsed)
    recovered = extract_structured_verdict_json(str(model_report.get("output_text") or ""))
    if not isinstance(recovered, Mapping):
        return None
    err = model_report.get("error")
    if (
        model_report.get("status") != "ok"
        and isinstance(err, Mapping)
        and err.get("failure_id") == "invalid_response"
    ):
        model_report["status"], model_report["error"] = "ok", None
    model_report["parsed_json"] = dict(recovered)
    return dict(recovered)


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
        system_instruction=canary_system_instruction(case),
        expect_json=True,
        http_transport=shared_loop_kwargs.get("http_transport"),
        probe_transport=shared_loop_kwargs.get("probe_transport"),
        usage_snapshot=shared_loop_kwargs.get("usage_snapshot"),
        budget_tracker=job_tracker,
        **_model_check_overrides(drafter_overrides),
    )
    recovered = _recover_canary_parsed_json(model_report)
    transport_ok = model_report.get("status") == "ok"
    grade = grade_reviewer_canary_response(case, str(model_report.get("output_text") or ""))
    normalized_verdict = normalize_canary_audit_verdict(
        recovered if recovered is not None else str(model_report.get("output_text") or "")
    )
    canary_verdict_valid = (
        transport_ok and normalized_verdict is not None and grade["observed_verdict"] != "unparsed"
    )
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
        "canary_verdict_valid": canary_verdict_valid,
        "normalized_audit_verdict": normalized_verdict,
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
    for dst, src in (
        ("skill_lift_delta", "skill_lift_delta"),
        ("incomplete_pair_rate", "incomplete_pair_rate"),
        ("balanced_score", f"{prefix}_balanced_score"),
        ("false_positive_rate", f"{prefix}_false_positive_rate"),
        ("latency_delta_ms", "latency_delta_ms"),
        ("token_delta", "token_delta"),
    ):
        pair_meta[dst] = binding.get(src)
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
            **({"allow_same_family": True} if active.get("local_checker_fallback") else {}),
        }
        if job_tracker is not None and accepts_tracker:
            kw["budget_tracker"] = job_tracker
        return dict(ctx["gate_loop_runner"](str(case["prompt"]), str(case["input_text"]), **kw))

    if uses_local and local_lock is not None:
        with local_lock:
            return _run()
    return _run()


def accepts_kwarg(func: Callable[..., Any], name: str) -> bool:
    """Return True when ``func`` accepts keyword argument ``name`` or ``**kwargs``."""
    try:
        params = inspect.signature(func).parameters.values()
    except (TypeError, ValueError):
        return False
    kinds = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    return any(
        p.kind == inspect.Parameter.VAR_KEYWORD or (p.name == name and p.kind in kinds)
        for p in params
    )


def init_sweep_tracker(
    harness_id: str,
    budget_tracker: CycleBudgetTracker | None,
    budget_config: CycleBudgetConfig | Mapping[str, Any] | None,
) -> CycleBudgetTracker:
    """Return ``budget_tracker`` or initialize a sweep tracker with isolated per-job caps."""
    if budget_tracker is not None:
        return budget_tracker
    resolved = resolve_cycle_budget(
        harness_id=harness_id,
        budget_config=budget_config,
        apply_default_iteration_cap=False,
    )
    isolated_conditions = tuple(
        cond for cond in resolved.halt_conditions if cond not in PER_JOB_HALT_CONDITIONS
    )
    return CycleBudgetTracker(replace(resolved, halt_conditions=isolated_conditions))


__all__ = [
    "PER_JOB_HALT_CONDITIONS",
    "accepts_kwarg",
    "build_job_budget_tracker",
    "flush_canary_trajectories",
    "group_local_jobs_by_model",
    "init_sweep_tracker",
    "invoke_sweep_job_call",
    "job_uses_local_slot",
    "rollup_job_budget",
    "run_reviewer_canary_job",
]
