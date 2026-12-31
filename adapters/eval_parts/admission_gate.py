"""Eval-sweep admission bridge for hard cooldown skips, variant isolation, and timeouts."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from adapters.eval_parts.infra_faults import build_skipped_cooling_metric, find_catalog_slot_entry
from adapters.eval_parts.runtime_policy import load_eval_runtime_policy
from adapters.quota import shared_governor
from adapters.quota_parts.admission import AdmissionDecision, TelemetryAdmissionController


def _opt_str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def resolve_sweep_admission_controller(ctx: Mapping[str, Any]) -> TelemetryAdmissionController:
    """Return existing ``TelemetryAdmissionController`` from ``ctx`` or build one cleanly."""
    existing = ctx.get("admission_controller")
    if isinstance(existing, TelemetryAdmissionController):
        return existing
    gov = ctx.get("quota_governor")
    active_gov = gov if gov is not None else shared_governor()
    loaded_local = ctx.get("loaded_local_models")
    controller = TelemetryAdmissionController(
        governor=active_gov,
        loaded_local_models=loaded_local if isinstance(loaded_local, list | set | tuple) else None,
        warehouse_signals=ctx.get("warehouse_signals"),
        routing_feedback=ctx.get("routing_feedback"),
        observed_latencies=ctx.get("observed_slot_latency_ms"),
    )
    if isinstance(ctx, dict):
        ctx["admission_controller"] = controller
    return controller


def build_variant_skip_metric(
    job: Mapping[str, Any], decision: AdmissionDecision
) -> dict[str, Any]:
    """Build a neutral variant-quarantined skip metric with ``reward_signal=None``."""
    raw_case = job.get("case")
    case: Mapping[str, Any] = raw_case if isinstance(raw_case, Mapping) else {}
    return {
        "pass_index": int(job.get("pass_index") or 1),
        "tested_role": str(job.get("tested_role") or "drafter"),
        "slot_id": str(job.get("display_slot_id") or job.get("slot_id") or ""),
        "base_slot_id": str(job.get("slot_id") or ""),
        "upstream_model": job.get("upstream_model_override"),
        "upstream_model_override": job.get("upstream_model_override"),
        "checker_slot_id": str(job.get("checker_slot_id") or ""),
        "case_id": str(case.get("case_id") or ""),
        "role_id": case.get("role_id"),
        "skill_id": case.get("skill_id"),
        "status": "blocked",
        "agreement_status": "blocked",
        "verdict_valid": False,
        "fault_owner": "drafter",
        "fault_scope": "variant",
        "latency_ms": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "thinking_tokens": 0,
        "rate_limited": False,
        "billing_required": False,
        "dead_model": False,
        "transient_error": False,
        "checker_infra": False,
        "infra_fault": True,
        "skipped_variant_quarantined": True,
        "failure_reason": "skipped_variant_quarantined",
        "fault_class": "SKIPPED_VARIANT_QUARANTINED",
        "fault_attribution": None,
        "last_http_status": None,
        "last_error_reason": (
            f"Skipped quarantined variant ({decision.cooling_key}); sibling models stay eligible."
        ),
        "quota_source": decision.quota_source,
        "estimated_cost_usd": 0.0,
        "reward_signal": None,
        "is_exploration_variant": bool(job.get("is_exploration_variant", False)),
    }


def evaluate_job_admission(  # noqa: PLR0913
    active: Mapping[str, Any],
    slot_id: str,
    d_ovr: Mapping[str, Any] | None,
    ctx: Mapping[str, Any],
    *,
    controller: TelemetryAdmissionController,
    base_timeout_seconds: float | None,
    base_concurrency: int | None = None,
) -> tuple[AdmissionDecision | None, dict[str, Any] | None]:
    """Run read-before-dispatch admission, returning ``(decision, skip_metric)``."""
    slot_entry = find_catalog_slot_entry(ctx.get("models_catalog"), slot_id)
    if slot_entry is None:
        return None, None
    upstream = _opt_str(active.get("upstream_model_override")) or _opt_str(
        d_ovr.get("upstream_model") if isinstance(d_ovr, Mapping) else None
    )
    sec_ovr = _opt_str(d_ovr.get("secret_ref") if isinstance(d_ovr, Mapping) else None)
    ep_ovr = _opt_str(d_ovr.get("endpoint_url") if isinstance(d_ovr, Mapping) else None)
    raw_pol = ctx.get("eval_runtime_policy")
    cold_t = (
        float(raw_pol.local_cold_load_timeout_seconds)
        if raw_pol is not None and hasattr(raw_pol, "local_cold_load_timeout_seconds")
        else float(load_eval_runtime_policy().local_cold_load_timeout_seconds)
    )
    decision = controller.admit(
        slot_entry,
        upstream_model=upstream,
        secret_ref_override=sec_ovr,
        endpoint_url_override=ep_ovr,
        is_cold_load=bool(active.get("local_cold_load")),
        base_timeout_seconds=base_timeout_seconds,
        cold_load_timeout_seconds=cold_t,
        base_concurrency=base_concurrency,
    )
    if decision.admitted:
        return decision, None
    if decision.scope == "variant":
        return decision, build_variant_skip_metric(active, decision)
    metric = build_skipped_cooling_metric(
        active,
        decision.remaining_seconds,
        decision.cooling_key,
        cooldown_scope=decision.scope or "pool",
    )
    metric["quota_source"] = decision.quota_source
    return decision, metric


def record_job_admission_outcome(  # noqa: PLR0913
    active: Mapping[str, Any],
    slot_id: str,
    d_ovr: Mapping[str, Any] | None,
    ctx: Mapping[str, Any],
    metric: Mapping[str, Any],
    *,
    controller: TelemetryAdmissionController,
) -> str | None:
    """Feed completed or failed job telemetry back into the admission controller."""
    if metric.get("fault_owner") == "checker" or metric.get("checker_infra"):
        return None
    slot_entry = find_catalog_slot_entry(ctx.get("models_catalog"), slot_id)
    if slot_entry is None:
        return None
    upstream = (
        _opt_str(metric.get("upstream_model"))
        or _opt_str(active.get("upstream_model_override"))
        or _opt_str(d_ovr.get("upstream_model") if isinstance(d_ovr, Mapping) else None)
    )
    sec_ovr = _opt_str(d_ovr.get("secret_ref") if isinstance(d_ovr, Mapping) else None)
    ep_ovr = _opt_str(d_ovr.get("endpoint_url") if isinstance(d_ovr, Mapping) else None)
    succeeded = str(metric.get("status") or "") == "ok" and not bool(metric.get("infra_fault"))
    return controller.record_outcome(
        slot_entry,
        upstream_model=upstream,
        latency_ms=int(metric.get("latency_ms") or 0),
        succeeded=succeeded,
        timed_out=bool(metric.get("job_timed_out"))
        or str(metric.get("failure_reason") or "") == "provider_timeout",
        status_code=(
            int(metric["last_http_status"])
            if isinstance(metric.get("last_http_status"), int)
            else None
        ),
        failure_reason=_opt_str(metric.get("failure_reason")),
        fault_class=_opt_str(metric.get("fault_class")),
        error_detail=_opt_str(metric.get("last_error_reason")),
        fault_scope=_opt_str(metric.get("fault_scope")),
        dead_model=bool(metric.get("dead_model")),
        rate_limited=bool(metric.get("rate_limited")),
        billing_required=bool(metric.get("billing_required")),
        secret_ref_override=sec_ovr,
        endpoint_url_override=ep_ovr,
    )


def record_completed_trajectory(  # noqa: PLR0913
    report: Mapping[str, Any],
    case: Mapping[str, Any],
    metric: Mapping[str, Any],
    *,
    ctx: Mapping[str, Any],
    log_lock: Any,
    pending_canaries: list[tuple[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any]]],
) -> None:
    """Append redacted trajectory or queue reviewer canary pair for paired logging."""
    from adapters.eval_parts.job_guards import enrich_trajectory_for_case  # noqa: PLC0415
    from adapters.model_check_parts.telemetry_log import append_trajectory_jsonl  # noqa: PLC0415

    traj = report.get("rl_trajectory_record")
    if ctx["trajectory_log_path"] is None or not isinstance(traj, Mapping):
        return
    if case.get("kind") == "reviewer_canary":
        with log_lock:
            pending_canaries.append((traj, case, metric))
        return
    enriched = enrich_trajectory_for_case(
        traj, case, metric, panel_provider_diversity=ctx.get("panel_provider_diversity")
    )
    with log_lock:
        append_trajectory_jsonl(
            ctx["trajectory_log_path"], enriched, catalogs_dir=ctx.get("catalogs_dir")
        )


def build_sweep_role_overrides(
    active: Mapping[str, Any], slot_id: str, checker_id: str, ctx: Mapping[str, Any]
) -> tuple[Mapping[str, Any] | None, Mapping[str, Any] | None]:
    """Build drafter and checker role overrides including explore token clamping and secrets."""
    from adapters.eval_parts.exploration import clamped_explore_max_tokens  # noqa: PLC0415
    from adapters.model_check_parts.loop_fallback import (  # noqa: PLC0415
        _apply_secret_backend_override,
    )

    ovr_args = (ctx["models_catalog"], ctx["preferred_secret_backend"], ctx["backends"])
    local_models = ctx.get("resolved_local_models") or {}
    local_endpoints = ctx.get("resolved_local_endpoints") or {}
    upstream_ovr = active.get("upstream_model_override") or local_models.get(slot_id)
    base_d: dict[str, Any] = {
        k: str(v)
        for k, v in (
            ("upstream_model", upstream_ovr),
            ("endpoint_url", local_endpoints.get(slot_id)),
        )
        if v
    }
    explore_pairs = ctx.get("explore_variant_pairs") or set()
    raw_variant = str(active.get("upstream_model_override") or "").strip()
    if raw_variant and (slot_id, raw_variant) in explore_pairs:
        base_d["max_output_tokens"] = clamped_explore_max_tokens(slot_id, ctx["models_catalog"])
    base_c = {
        k: str(v)
        for k, v in (
            ("upstream_model", local_models.get(checker_id)),
            ("endpoint_url", local_endpoints.get(checker_id)),
        )
        if v
    }
    return (
        _apply_secret_backend_override(slot_id, base_d or None, *ovr_args),
        _apply_secret_backend_override(checker_id, base_c or None, *ovr_args),
    )


def _is_flagged_reason(run: Mapping[str, Any], flag: str) -> bool:
    return bool(run.get(flag, False)) or str(run.get("failure_reason") or "").strip() == flag


def _is_passed_eval_run(run: Mapping[str, Any]) -> bool:
    if run.get("benchmark_passed") is False:
        return False
    return (
        str(run.get("status", "")).strip() == "ok"
        and str(run.get("agreement_status", "")).strip() == "agreed"
    )


def _safe_int(value: Any) -> int:
    return (
        max(0, int(value)) if isinstance(value, int | float) and not isinstance(value, bool) else 0
    )


def _safe_float(value: Any) -> float:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def collect_bucket_series(bucket_runs: Any) -> dict[str, Any]:
    """Collect per-bucket counts, latencies, tokens, and rewards excluding admission skips."""
    from adapters.eval_parts.infra_faults import (  # noqa: PLC0415
        is_infra_fault_metric,
        is_neutral_reward_metric,
    )
    from adapters.eval_parts.runtime_policy import record_bucket_latency_sample  # noqa: PLC0415

    passed = verdict_ok = rate_hits = billing_hits = dead_hits = transient_hits = 0
    checker_faults = infra_faults = cooling_skips = slot_timeout_skips = variant_skips = 0
    cap_runs = 0
    lat_buckets: tuple[list[int], list[int], list[int], list[int]] = ([], [], [], [])
    in_tok: list[int] = []
    out_tok: list[int] = []
    rewards: list[float] = []
    for run in bucket_runs:
        is_checker = run.get("fault_owner") == "checker" or bool(run.get("checker_infra"))
        is_neutral = (not is_checker) and is_neutral_reward_metric(run)
        is_infra = (not is_checker) and is_infra_fault_metric(run)
        is_pool_skip = (not is_checker) and _is_flagged_reason(run, "skipped_pool_cooling")
        is_to_skip = (not is_checker) and _is_flagged_reason(run, "skipped_slot_timeout_cooling")
        is_var_skip = (not is_checker) and _is_flagged_reason(run, "skipped_variant_quarantined")
        checker_faults += int(is_checker)
        infra_faults += int(is_infra)
        run_passed = False
        if not is_checker:
            rate_hits += int(bool(run.get("rate_limited", False)))
            billing_hits += int(_is_flagged_reason(run, "billing_required"))
            dead_hits += int(bool(run.get("dead_model", False)))
            transient_hits += int(bool(run.get("transient_error", False)))
            cooling_skips += int(is_pool_skip)
            slot_timeout_skips += int(is_to_skip)
            variant_skips += int(is_var_skip)
            if not is_infra:
                cap_runs += 1
                run_passed = _is_passed_eval_run(run)
                passed += int(run_passed)
                verdict_ok += int(bool(run.get("verdict_valid", False)))
        record_bucket_latency_sample(run, run_passed, lat_buckets)
        if not (is_pool_skip or is_to_skip or is_var_skip):
            in_tok.append(_safe_int(run.get("input_tokens")))
            out_tok.append(_safe_int(run.get("output_tokens")))
        if not run.get("checker_infra") and not is_neutral and run.get("reward_signal") is not None:
            rewards.append(_safe_float(run.get("reward_signal")))
    steady_passing, cold_passing, warm_lat, cold_lat = lat_buckets
    return {
        "passed": passed,
        "verdict_ok": verdict_ok,
        "rate_hits": rate_hits,
        "billing_hits": billing_hits,
        "dead_hits": dead_hits,
        "transient_hits": transient_hits,
        "checker_faults": checker_faults,
        "infra_faults": infra_faults,
        "cooling_skips": cooling_skips,
        "slot_timeout_skips": slot_timeout_skips,
        "variant_skips": variant_skips,
        "capability_runs": cap_runs,
        "steady_passing_latencies": steady_passing,
        "cold_passing_latencies": cold_passing,
        "warm_latencies": warm_lat,
        "cold_latencies": cold_lat,
        "in_tok": in_tok,
        "out_tok": out_tok,
        "rewards": rewards,
    }


__all__ = [
    "build_sweep_role_overrides",
    "build_variant_skip_metric",
    "collect_bucket_series",
    "evaluate_job_admission",
    "record_completed_trajectory",
    "record_job_admission_outcome",
    "resolve_sweep_admission_controller",
]
