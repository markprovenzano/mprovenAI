"""Declarative eval runtime and coverage-targeting policies loaded from catalogs."""

from __future__ import annotations

import json
import statistics
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.budget import CycleBudgetTracker
from adapters.model_check_parts.gate_loop import _resolve_loop_harness_profile
from adapters.model_check_parts.reports import _ensure_safe_output_path
from adapters.model_check_parts.telemetry_log import (
    append_trajectory_jsonl,
    validate_and_redact_trajectory,
)
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import build_trajectory_record, redact_payload_values

DEFAULT_EVAL_BENCHMARKS_PATH = Path("catalogs/eval_benchmarks.json")


@dataclass(frozen=True)
class EvalRuntimePolicy:
    """Declarative slow-lane classification thresholds, short-circuit bounds, and VRAM headroom."""

    slow_lane_latency_p95_ms: int = 2500
    slow_lane_timeout_seconds: float = 90.0
    slot_timeout_cooldown_seconds: float = 10.0
    local_cold_load_timeout_seconds: float = 180.0
    local_cold_load_swap_fallback_ms: int = 25000
    local_untested_case_estimate_ms: int = 25000
    local_pass1_fair_unit_cap: int = 5
    checker_infra_repeat_limit: int = 2
    variant_rate_limit_threshold: int = 1
    slot_rate_limit_threshold: int = 2
    variant_timeout_threshold: int = 1
    slot_timeout_threshold: int = 2
    min_samples_for_pareto: int = 2
    min_samples_for_fast_reliable: int = 2
    max_infra_fault_rate_for_fast_reliable: float = 0.25
    executable_grader_timeout_seconds: float = 10.0


@dataclass(frozen=True)
class CoverageTargetingPolicy:
    """Declarative thresholds governing coverage-first and weakness-targeted scheduling."""

    proven_min_samples: int = 6
    proven_pass_rate_floor: float = 0.9
    maintenance_case_limit: int = 1
    under_sampled_threshold: int = 3
    weak_rubber_stamp_floor: float = 0.15
    weak_false_positive_floor: float = 0.15


def _int_at_least(raw: Mapping[str, Any], key: str, default: int, floor: int = 1) -> int:
    val = raw.get(key)
    return val if isinstance(val, int) and not isinstance(val, bool) and val >= floor else default


def _pos_float(raw: Mapping[str, Any], key: str, default: float) -> float:
    val = raw.get(key)
    if isinstance(val, int | float) and not isinstance(val, bool) and float(val) > 0:
        return float(val)
    return default


def _unit_float(raw: Mapping[str, Any], key: str, default: float) -> float:
    val = raw.get(key)
    if isinstance(val, int | float) and not isinstance(val, bool) and 0.0 <= float(val) <= 1.0:
        return float(val)
    return default


def _load_benchmarks_doc(path: Path) -> Mapping[str, Any]:
    loaded, err = load_catalog_payload(path)
    return loaded if err is None and isinstance(loaded, Mapping) else {}


def eval_runtime_policy_from_catalog(catalog: Mapping[str, Any] | None) -> EvalRuntimePolicy:
    """Parse ``eval_runtime_policy`` from a loaded benchmarks catalog mapping."""
    raw = catalog.get("eval_runtime_policy") if isinstance(catalog, Mapping) else None
    if not isinstance(raw, Mapping):
        return EvalRuntimePolicy()
    return EvalRuntimePolicy(
        slow_lane_latency_p95_ms=_int_at_least(raw, "slow_lane_latency_p95_ms", 2500),
        slow_lane_timeout_seconds=_pos_float(raw, "slow_lane_timeout_seconds", 90.0),
        slot_timeout_cooldown_seconds=_pos_float(raw, "slot_timeout_cooldown_seconds", 10.0),
        local_cold_load_timeout_seconds=_pos_float(raw, "local_cold_load_timeout_seconds", 180.0),
        local_cold_load_swap_fallback_ms=_int_at_least(
            raw, "local_cold_load_swap_fallback_ms", 25000, 0
        ),
        local_untested_case_estimate_ms=_int_at_least(
            raw, "local_untested_case_estimate_ms", 25000
        ),
        local_pass1_fair_unit_cap=_int_at_least(raw, "local_pass1_fair_unit_cap", 5),
        checker_infra_repeat_limit=_int_at_least(raw, "checker_infra_repeat_limit", 2),
        variant_rate_limit_threshold=_int_at_least(raw, "variant_rate_limit_threshold", 1),
        slot_rate_limit_threshold=_int_at_least(raw, "slot_rate_limit_threshold", 2),
        variant_timeout_threshold=_int_at_least(raw, "variant_timeout_threshold", 1),
        slot_timeout_threshold=_int_at_least(raw, "slot_timeout_threshold", 2),
        min_samples_for_pareto=_int_at_least(raw, "min_samples_for_pareto", 2),
        min_samples_for_fast_reliable=_int_at_least(raw, "min_samples_for_fast_reliable", 2),
        max_infra_fault_rate_for_fast_reliable=_unit_float(
            raw, "max_infra_fault_rate_for_fast_reliable", 0.25
        ),
        executable_grader_timeout_seconds=_pos_float(
            raw, "executable_grader_timeout_seconds", 10.0
        ),
    )


def coverage_targeting_policy_from_catalog(
    catalog: Mapping[str, Any] | None,
) -> CoverageTargetingPolicy:
    """Parse ``coverage_targeting_policy`` from a loaded benchmarks catalog mapping."""
    raw = catalog.get("coverage_targeting_policy") if isinstance(catalog, Mapping) else None
    if not isinstance(raw, Mapping):
        return CoverageTargetingPolicy()
    return CoverageTargetingPolicy(
        proven_min_samples=_int_at_least(raw, "proven_min_samples", 6),
        proven_pass_rate_floor=_unit_float(raw, "proven_pass_rate_floor", 0.9),
        maintenance_case_limit=_int_at_least(raw, "maintenance_case_limit", 1),
        under_sampled_threshold=_int_at_least(raw, "under_sampled_threshold", 3),
        weak_rubber_stamp_floor=_unit_float(raw, "weak_rubber_stamp_floor", 0.15),
        weak_false_positive_floor=_unit_float(raw, "weak_false_positive_floor", 0.15),
    )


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


def cold_warm_latency_summary(
    warm_latencies: Sequence[int], cold_latencies: Sequence[int]
) -> dict[str, Any]:
    """Build compact warm and cold P50 plus overhead fields for bucket summaries."""
    warm_p50 = round(float(statistics.median(warm_latencies)), 1) if warm_latencies else None
    cold_p50 = round(float(statistics.median(cold_latencies)), 1) if cold_latencies else None
    overhead = (
        round(max(0.0, cold_p50 - warm_p50), 1)
        if cold_p50 is not None and warm_p50 is not None
        else None
    )
    return {
        "warm_runs": len(warm_latencies),
        "warm_p50_ms": warm_p50,
        "cold_load_runs": len(cold_latencies),
        "cold_load_latency_ms": cold_p50,
        "cold_load_p50_ms": cold_p50,
        "cold_load_overhead_ms": overhead,
    }


def parse_step_case_fields(
    step_name: str, variant_prefix: str = "eval_variant_"
) -> tuple[str, str | None, str | None]:
    """Parse ``(case_id, role_id, skill_id)`` from a trajectory ``step_name``."""
    clean = step_name.removeprefix(variant_prefix).strip() or "trajectory_step"
    if clean.startswith("eval_role_") and len(clean) > len("eval_role_"):
        return f"role:{clean[10:]}", clean[10:], None
    if clean.startswith("eval_skill_") and len(clean) > len("eval_skill_"):
        skill_id = clean[11:].replace("_", "-")
        return f"skill:{skill_id}", None, skill_id
    return clean, None, None


def extract_role_and_skill(case_id: str, payload: Mapping[str, Any]) -> tuple[str, str]:
    """Extract normalized ``(role_id, skill_id)`` from a trajectory payload or case ID."""
    role = str(payload.get("role_id") or "").strip()
    if not role and case_id.startswith("role:"):
        role = case_id[5:].strip()
    skill = str(payload.get("skill_id") or "").strip()
    if not skill and isinstance(payload.get("skill_ids"), list) and payload["skill_ids"]:
        skill = str(payload["skill_ids"][0] or "").strip()
    if not skill and case_id.startswith("skill:"):
        skill = case_id[6:].strip()
    return role, skill


def parse_json_mapping(raw: Any) -> Mapping[str, Any]:
    """Decode a JSON string into a mapping, returning an empty mapping on malformed input."""
    try:
        parsed = json.loads(str(raw)) if raw else None
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, Mapping) else {}


def append_sweep_halt_trace(
    tracker: CycleBudgetTracker, ctx: Mapping[str, Any], log_lock: threading.Lock
) -> None:
    """Emit a redacted budget-halt trajectory trace when a sweep cycle halts cleanly."""
    log_path = ctx.get("trajectory_log_path")
    if log_path is None or not tracker.halted:
        return
    shared_kw = ctx.get("shared_loop_kwargs") or {}
    profile = _resolve_loop_harness_profile(str(shared_kw.get("harness_id") or "dev"))
    halt = tracker.to_trajectory_budget_halt()
    reason = str(tracker.halt_reason or "budget_cap_reached")
    record = build_trajectory_record(
        profile=profile,
        step_name="eval_sweep_budget_halt",
        phase_before="EVAL_SWEEP",
        phase_after=None,
        status="blocked",
        reward_signal=-0.5,
        stages_executed=["budget_guardrail_halt", "emit_telemetry"],
        failure_ids=list(dict.fromkeys(["budget_cap_reached", reason])),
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


def write_routing_feedback_json(
    feedback: Mapping[str, Any], output_path: Path | str, *, catalogs_dir: Path | None = None
) -> str:
    """Persist a redacted routing-feedback snapshot strictly outside ``catalogs/``."""
    target = _ensure_safe_output_path(output_path, catalogs_dir=catalogs_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    redacted = dict(redact_payload_values(feedback, redact_pii=True))
    target.write_text(json.dumps(redacted, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return str(target)


def resolve_job_local_load_state(
    job: Mapping[str, Any], *, local_slots: Any = None
) -> tuple[str | None, bool]:
    """Resolve ``(local_load_state, is_cold_load)`` strictly for local drafter jobs."""
    if local_slots is not None and str(job.get("slot_id") or "").strip() not in local_slots:
        return None, False
    raw_state = str(job.get("local_load_state") or "").strip()
    if raw_state in {"preloaded_warm", "cold_load"}:
        return raw_state, raw_state == "cold_load"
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
    "load_eval_runtime_policy",
    "parse_json_mapping",
    "parse_step_case_fields",
    "record_bucket_latency_sample",
    "resolve_job_local_load_state",
    "write_routing_feedback_json",
]
