"""Declarative eval runtime and coverage-targeting policies loaded from catalogs."""

from __future__ import annotations

import statistics
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adapters.budget import CycleBudgetTracker
from adapters.eval_parts.faults.runtime_exclusions import (
    cold_warm_latency_summary,
    parse_json_mapping,
    write_routing_feedback_json,
)
from adapters.eval_parts.scheduling.exploration_pools import (
    default_eval_benchmarks_section,
    extract_role_and_skill,
    load_default_pareto_viability_floor,
    parse_step_case_fields,
)
from adapters.model_check_parts.gate_loop import _resolve_loop_harness_profile
from adapters.model_check_parts.telemetry import (
    append_trajectory_jsonl,
    validate_and_redact_trajectory,
)
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import build_trajectory_record

DEFAULT_EVAL_BENCHMARKS_PATH = Path("catalogs/eval_benchmarks.json")


def _ei(key: str, floor: int = 1) -> Any:
    return field(
        default_factory=lambda: max(
            floor, int(default_eval_benchmarks_section("eval_runtime_policy")[key])
        )
    )


def _ef(key: str) -> Any:
    return field(
        default_factory=lambda: float(default_eval_benchmarks_section("eval_runtime_policy")[key])
    )


def _ci(key: str, floor: int = 1) -> Any:
    return field(
        default_factory=lambda: max(
            floor, int(default_eval_benchmarks_section("coverage_targeting_policy")[key])
        )
    )


def _cf(key: str) -> Any:
    return field(
        default_factory=lambda: float(
            default_eval_benchmarks_section("coverage_targeting_policy")[key]
        )
    )


@dataclass(frozen=True)
class EvalRuntimePolicy:
    """Declarative slow-lane classification thresholds, short-circuit bounds, and VRAM headroom."""

    slow_lane_latency_p95_ms: int = _ei("slow_lane_latency_p95_ms")
    slow_lane_timeout_seconds: float = _ef("slow_lane_timeout_seconds")
    slot_timeout_cooldown_seconds: float = _ef("slot_timeout_cooldown_seconds")
    local_cold_load_timeout_seconds: float = _ef("local_cold_load_timeout_seconds")
    local_cold_load_swap_fallback_ms: int = _ei("local_cold_load_swap_fallback_ms", 0)
    local_untested_case_estimate_ms: int = _ei("local_untested_case_estimate_ms")
    local_pass1_fair_unit_cap: int = _ei("local_pass1_fair_unit_cap")
    checker_infra_repeat_limit: int = _ei("checker_infra_repeat_limit")
    variant_rate_limit_threshold: int = _ei("variant_rate_limit_threshold")
    slot_rate_limit_threshold: int = _ei("slot_rate_limit_threshold")
    variant_timeout_threshold: int = _ei("variant_timeout_threshold")
    slot_timeout_threshold: int = _ei("slot_timeout_threshold")
    min_samples_for_pareto: int = _ei("min_samples_for_pareto")
    min_samples_for_fast_reliable: int = _ei("min_samples_for_fast_reliable")
    max_infra_fault_rate_for_fast_reliable: float = _ef("max_infra_fault_rate_for_fast_reliable")
    executable_grader_timeout_seconds: float = _ef("executable_grader_timeout_seconds")


@dataclass(frozen=True)
class CoverageTargetingPolicy:
    """Declarative thresholds governing coverage-first and weakness-targeted scheduling."""

    proven_min_samples: int = _ci("proven_min_samples")
    proven_pass_rate_floor: float = _cf("proven_pass_rate_floor")
    maintenance_case_limit: int = _ci("maintenance_case_limit")
    under_sampled_threshold: int = _ci("under_sampled_threshold")
    weak_rubber_stamp_floor: float = _cf("weak_rubber_stamp_floor")
    weak_false_positive_floor: float = _cf("weak_false_positive_floor")


def _int_at_least(raw: Mapping[str, Any], key: str, default: int, floor: int = 1) -> int:
    val = raw.get(key)
    return val if isinstance(val, int) and not isinstance(val, bool) and val >= floor else default


def _pos_float(raw: Mapping[str, Any], key: str, default: float) -> float:
    v = raw.get(key)
    return (
        float(v)
        if isinstance(v, int | float) and not isinstance(v, bool) and float(v) > 0
        else default
    )


def _unit_float(raw: Mapping[str, Any], key: str, default: float) -> float:
    v = raw.get(key)
    return (
        float(v)
        if isinstance(v, int | float) and not isinstance(v, bool) and 0.0 <= float(v) <= 1.0
        else default
    )


def _load_benchmarks_doc(path: Path) -> Mapping[str, Any]:
    loaded, err = load_catalog_payload(path)
    return loaded if err is None and isinstance(loaded, Mapping) else {}


def eval_runtime_policy_from_catalog(catalog: Mapping[str, Any] | None) -> EvalRuntimePolicy:
    """Parse ``eval_runtime_policy`` from a loaded benchmarks catalog mapping."""
    raw = catalog.get("eval_runtime_policy") if isinstance(catalog, Mapping) else None
    base = EvalRuntimePolicy()
    if not isinstance(raw, Mapping):
        return base
    int_keys = (
        "slow_lane_latency_p95_ms",
        "local_untested_case_estimate_ms",
        "local_pass1_fair_unit_cap",
        "checker_infra_repeat_limit",
        "variant_rate_limit_threshold",
        "slot_rate_limit_threshold",
        "variant_timeout_threshold",
        "slot_timeout_threshold",
        "min_samples_for_pareto",
        "min_samples_for_fast_reliable",
    )
    pos_keys = (
        "slow_lane_timeout_seconds",
        "slot_timeout_cooldown_seconds",
        "local_cold_load_timeout_seconds",
        "executable_grader_timeout_seconds",
    )
    vals: dict[str, Any] = {k: _int_at_least(raw, k, getattr(base, k)) for k in int_keys}
    vals["local_cold_load_swap_fallback_ms"] = _int_at_least(
        raw, "local_cold_load_swap_fallback_ms", base.local_cold_load_swap_fallback_ms, 0
    )
    vals.update({k: _pos_float(raw, k, getattr(base, k)) for k in pos_keys})
    vals["max_infra_fault_rate_for_fast_reliable"] = _unit_float(
        raw, "max_infra_fault_rate_for_fast_reliable", base.max_infra_fault_rate_for_fast_reliable
    )
    return EvalRuntimePolicy(**vals)


def coverage_targeting_policy_from_catalog(
    catalog: Mapping[str, Any] | None,
) -> CoverageTargetingPolicy:
    """Parse ``coverage_targeting_policy`` from a loaded benchmarks catalog mapping."""
    raw = catalog.get("coverage_targeting_policy") if isinstance(catalog, Mapping) else None
    base = CoverageTargetingPolicy()
    if not isinstance(raw, Mapping):
        return base
    ik = ("proven_min_samples", "maintenance_case_limit", "under_sampled_threshold")
    uk = ("proven_pass_rate_floor", "weak_rubber_stamp_floor", "weak_false_positive_floor")
    vals: dict[str, Any] = {k: _int_at_least(raw, k, getattr(base, k)) for k in ik}
    vals.update({k: _unit_float(raw, k, getattr(base, k)) for k in uk})
    return CoverageTargetingPolicy(**vals)


def load_eval_runtime_policy(
    path: Path = DEFAULT_EVAL_BENCHMARKS_PATH, *, catalog: Mapping[str, Any] | None = None
) -> EvalRuntimePolicy:
    """Load declarative slow-lane and local cold-load timeout policy from catalogs."""
    return eval_runtime_policy_from_catalog(
        catalog if isinstance(catalog, Mapping) else _load_benchmarks_doc(path)
    )


def load_coverage_targeting_policy(
    path: Path = DEFAULT_EVAL_BENCHMARKS_PATH, *, catalog: Mapping[str, Any] | None = None
) -> CoverageTargetingPolicy:
    """Load declarative coverage-targeting thresholds from catalogs."""
    return coverage_targeting_policy_from_catalog(
        catalog if isinstance(catalog, Mapping) else _load_benchmarks_doc(path)
    )


def _run_positive_latency(run: Mapping[str, Any]) -> int | None:
    lat = run.get("latency_ms")
    return (
        int(lat)
        if isinstance(lat, int | float) and not isinstance(lat, bool) and int(lat) > 0
        else None
    )


def _run_is_warm_pass(run: Mapping[str, Any]) -> bool:
    if run.get("checker_infra"):
        return False
    passed = (
        bool(run.get("benchmark_passed"))
        if "benchmark_passed" in run
        else (run.get("status") == "ok" and run.get("agreement_status") == "agreed")
    )
    return passed and (
        run.get("local_load_state") == "preloaded_warm"
        or (run.get("local_cold_load") is False and run.get("local_load_state") is not None)
    )


def _run_model_key(run: Mapping[str, Any]) -> tuple[str, str]:
    return str(run.get("slot_id") or ""), str(run.get("upstream_model") or "").strip().lower()


def attach_cold_load_overhead(runs: Sequence[Mapping[str, Any]]) -> None:
    """Compute ``cold_load_overhead_ms`` on cold runs where a warm baseline exists."""
    warm_by_key: dict[tuple[str, str], list[int]] = {}
    for run in runs:
        if _run_is_warm_pass(run) and (lat := _run_positive_latency(run)) is not None:
            warm_by_key.setdefault(_run_model_key(run), []).append(lat)
    warm_med = {k: int(round(statistics.median(v))) for k, v in warm_by_key.items() if v}
    for run in runs:
        if not isinstance(run, dict):
            continue
        is_cold = run.get("local_load_state") == "cold_load" or bool(run.get("local_cold_load"))
        if (
            is_cold
            and (lat := _run_positive_latency(run)) is not None
            and (base := warm_med.get(_run_model_key(run))) is not None
        ):
            run["cold_load_overhead_ms"] = max(0, lat - base)


def record_bucket_latency_sample(
    run: Mapping[str, Any],
    run_passed: bool,
    buckets: tuple[list[int], list[int], list[int], list[int]],
) -> None:
    """Append positive run latency into steady-passing, cold-passing, warm, and cold series."""
    if (lat_val := _run_positive_latency(run)) is None:
        return
    steady_passing, cold_passing, warm_all, cold_all = buckets
    load_state = str(run.get("local_load_state") or "").strip()
    if load_state == "cold_load" or bool(run.get("local_cold_load")):
        cold_all.append(lat_val)
        if run_passed:
            cold_passing.append(lat_val)
    elif run_passed:
        steady_passing.append(lat_val)
    if load_state == "preloaded_warm":
        warm_all.append(lat_val)


def append_sweep_halt_trace(
    tracker: CycleBudgetTracker, ctx: Mapping[str, Any], log_lock: threading.Lock
) -> None:
    """Emit a redacted budget-halt trajectory trace when a sweep cycle halts cleanly."""
    if (log_path := ctx.get("trajectory_log_path")) is None or not tracker.halted:
        return
    profile = _resolve_loop_harness_profile(
        str((ctx.get("shared_loop_kwargs") or {}).get("harness_id") or "dev")
    )
    halt = tracker.to_trajectory_budget_halt()
    record = build_trajectory_record(
        profile=profile,
        step_name="eval_sweep_budget_halt",
        phase_before="EVAL_SWEEP",
        phase_after=None,
        status="blocked",
        reward_signal=-0.5,
        stages_executed=["budget_guardrail_halt", "emit_telemetry"],
        failure_ids=list(
            dict.fromkeys(["budget_cap_reached", str(tracker.halt_reason or "budget_cap_reached")])
        ),
        latency_ms=int(halt.get("elapsed_ms") or 0),
        estimated_cost_usd=float(halt.get("estimated_cost_usd") or 0.0),
        input_tokens=int(halt.get("total_tokens_used") or 0),
        output_tokens=0,
        attempt_count=max(1, int(halt.get("iterations_used") or 1)),
        redact_pii=True,
    )
    record["budget_halt"] = halt
    with log_lock:
        append_trajectory_jsonl(
            log_path, validate_and_redact_trajectory(record), catalogs_dir=ctx.get("catalogs_dir")
        )


def resolve_job_local_load_state(
    job: Mapping[str, Any], *, local_slots: Any = None
) -> tuple[str | None, bool]:
    """Resolve ``(local_load_state, is_cold_load)`` strictly for local drafter jobs."""
    if local_slots is not None and str(job.get("slot_id") or "").strip() not in local_slots:
        return None, False
    if (raw := str(job.get("local_load_state") or "").strip()) in {"preloaded_warm", "cold_load"}:
        return raw, raw == "cold_load"
    if job.get("local_cold_load") is None:
        return None, False
    is_cold = bool(job["local_cold_load"])
    return ("cold_load" if is_cold else "preloaded_warm"), is_cold


__all__ = [
    "CoverageTargetingPolicy",
    "EvalRuntimePolicy",
    "append_sweep_halt_trace",
    "attach_cold_load_overhead",
    "cold_warm_latency_summary",
    "coverage_targeting_policy_from_catalog",
    "eval_runtime_policy_from_catalog",
    "extract_role_and_skill",
    "load_coverage_targeting_policy",
    "load_default_pareto_viability_floor",
    "load_eval_runtime_policy",
    "parse_json_mapping",
    "parse_step_case_fields",
    "record_bucket_latency_sample",
    "resolve_job_local_load_state",
    "write_routing_feedback_json",
]
