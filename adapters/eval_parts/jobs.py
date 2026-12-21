"""Execute one scheduled eval job per drafter slot and skip repeated checker faults."""

from __future__ import annotations

import inspect
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from adapters.budget import CycleBudgetConfig, CycleBudgetTracker, resolve_cycle_budget
from adapters.model_check_parts.gate_loop import _resolve_loop_harness_profile
from adapters.model_check_parts.loop_fallback import _apply_secret_backend_override
from adapters.model_check_parts.telemetry_log import (
    append_trajectory_jsonl,
    validate_and_redact_trajectory,
)
from mprovenAI.harness.runtime_policy import build_trajectory_record

from . import benchmarks as _benchmarks
from .exploration import clamped_explore_max_tokens
from .metrics import extract_run_metric, variant_step_name

CHECKER_INFRA_REPEAT_LIMIT = 2


class CheckerHealth:
    """Thread-safe count of checker infrastructure faults during one sweep."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}
        self._excluded: set[str] = set()

    def excluded(self) -> set[str]:
        """Return checker slot ids that have repeated infrastructure faults."""
        with self._lock:
            return set(self._excluded)

    def note_infra(self, checker_id: str) -> None:
        """Count one infrastructure fault and exclude the checker once it repeats."""
        clean = checker_id.strip()
        if not clean:
            return
        with self._lock:
            count = self._counts.get(clean, 0) + 1
            self._counts[clean] = count
            if count >= CHECKER_INFRA_REPEAT_LIMIT:
                self._excluded.add(clean)


def replacement_checker(
    job: Mapping[str, Any], excluded: set[str], discovery: Mapping[str, Any]
) -> str:
    """Return the scheduled checker, or the next ready peer once it is excluded."""
    current = str(job["checker_slot_id"])
    if current not in excluded:
        return current
    ready = discovery.get("selected_slots") or discovery.get("all_ready_slots")
    if not isinstance(ready, Sequence) or isinstance(ready, str | bytes):
        return current
    drafter = str(job["slot_id"])
    blocked = {drafter, *excluded}
    pool = [str(slot) for slot in ready if str(slot) not in blocked]
    if not pool:
        return current
    offset = max(0, int(job.get("pass_index") or 1) - 1)
    return pool[offset % len(pool)]


def _prepared_job(job: Mapping[str, Any], health: CheckerHealth, ctx: Mapping[str, Any]) -> dict:
    updated = dict(job)
    if not ctx.get("rotate_checker"):
        return updated
    updated["checker_slot_id"] = replacement_checker(
        updated, health.excluded(), ctx.get("discovery") or {}
    )
    return updated


def _accepts_kwarg(func: Callable[..., Any], name: str) -> bool:
    try:
        params = inspect.signature(func).parameters.values()
    except (TypeError, ValueError):
        return False
    kinds = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    return any(
        p.kind == inspect.Parameter.VAR_KEYWORD or (p.name == name and p.kind in kinds)
        for p in params
    )


def _append_sweep_halt_trace(
    tracker: CycleBudgetTracker, ctx: Mapping[str, Any], log_lock: threading.Lock
) -> None:
    log_path = ctx.get("trajectory_log_path")
    if log_path is None or not tracker.halted:
        return
    shared_kw = ctx.get("shared_loop_kwargs") or {}
    harness_id = str(shared_kw.get("harness_id") or "dev")
    profile = _resolve_loop_harness_profile(harness_id)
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
    validated = validate_and_redact_trajectory(record)
    with log_lock:
        append_trajectory_jsonl(log_path, validated, catalogs_dir=ctx.get("catalogs_dir"))


def _build_role_overrides(
    active: Mapping[str, Any], slot_id: str, checker_id: str, ctx: Mapping[str, Any]
) -> tuple[Mapping[str, Any] | None, Mapping[str, Any] | None]:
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


def _record_job_budget(
    tracker: CycleBudgetTracker | None,
    report: Mapping[str, Any],
    metric: Mapping[str, Any],
) -> None:
    if tracker is None or isinstance(report.get("budget_guardrails"), Mapping):
        return
    tracker.record_call(
        tokens=int(metric.get("input_tokens") or 0) + int(metric.get("output_tokens") or 0),
        cost_usd=float(metric.get("estimated_cost_usd") or 0.0),
        latency_ms=int(metric.get("latency_ms") or 0),
        succeeded=metric.get("status") == "ok",
    )


def _execute_job(
    job: Mapping[str, Any],
    *,
    ctx: Mapping[str, Any],
    health: CheckerHealth,
    local_lock: threading.Lock,
    log_lock: threading.Lock,
) -> dict[str, Any] | None:
    tracker: CycleBudgetTracker | None = ctx.get("budget_tracker")
    if tracker is not None and not tracker.check_before_call().allowed:
        tracker.note_skipped_item()
        return None
    active = _prepared_job(job, health, ctx)
    slot_id, checker_id = str(active["slot_id"]), str(active["checker_slot_id"])
    case = active["case"]
    uses_local = slot_id in ctx["local_slot_set"] or checker_id in ctx["local_slot_set"]
    goal: dict[str, Any] = {"complexity": "standard"}
    if case.get("delegation_tier"):
        goal["delegation_tier"] = str(case["delegation_tier"])
    d_ovr, c_ovr = _build_role_overrides(active, slot_id, checker_id, ctx)
    step_name = str(case["step_name"])
    kw: dict[str, Any] = {
        **ctx["shared_loop_kwargs"],
        "drafter_slot_id": slot_id,
        "checker_slot_id": checker_id,
        "checker_prompt": str(case["checker_prompt"]),
        "step_name": (
            variant_step_name(step_name) if active.get("upstream_model_override") else step_name
        ),
        "expect_step_decision": bool(case.get("expect_step_decision")),
        "goal": goal,
        "drafter_overrides": d_ovr,
        "checker_overrides": c_ovr,
        "expect_audit_verdict": True,
        "auto_probe": False,
    }
    runner = ctx["gate_loop_runner"]
    if tracker is not None and _accepts_kwarg(runner, "budget_tracker"):
        kw["budget_tracker"] = tracker
    if uses_local:
        with local_lock:
            report = dict(runner(str(case["prompt"]), str(case["input_text"]), **kw))
    else:
        report = dict(runner(str(case["prompt"]), str(case["input_text"]), **kw))
    traj = report.get("rl_trajectory_record")
    if ctx["trajectory_log_path"] is not None and isinstance(traj, Mapping):
        with log_lock:
            append_trajectory_jsonl(
                ctx["trajectory_log_path"], traj, catalogs_dir=ctx.get("catalogs_dir")
            )
    metric = extract_run_metric(active, report)
    _record_job_budget(tracker, report, metric)
    if ctx.get("rotate_checker") and metric.get("checker_infra"):
        health.note_infra(checker_id)
    return _benchmarks.attach_benchmark_grade(metric, active, report)


def run_scheduled_jobs(
    jobs: Sequence[Mapping[str, Any]], *, ctx: Mapping[str, Any], max_concurrency: int
) -> list[dict[str, Any]]:
    """Run each scheduled job once, retargeting rotated checkers and honoring cycle budgets."""
    if not jobs:
        return []
    health, local_lock, log_lock = CheckerHealth(), threading.Lock(), threading.Lock()
    tracker: CycleBudgetTracker | None = ctx.get("budget_tracker")
    with ThreadPoolExecutor(max_workers=min(max_concurrency, len(jobs))) as pool:
        futures = [
            pool.submit(
                _execute_job,
                job,
                ctx=ctx,
                health=health,
                local_lock=local_lock,
                log_lock=log_lock,
            )
            for job in jobs
        ]
        results = [item for future in futures if (item := future.result()) is not None]
    if tracker is not None and tracker.halted:
        _append_sweep_halt_trace(tracker, ctx, log_lock)
    return results


def init_sweep_tracker(
    harness_id: str,
    budget_tracker: CycleBudgetTracker | None,
    budget_config: CycleBudgetConfig | Mapping[str, Any] | None,
) -> CycleBudgetTracker:
    """Return ``budget_tracker`` or initialize a catalog-backed tracker for one eval sweep."""
    if budget_tracker is not None:
        return budget_tracker
    return CycleBudgetTracker(
        resolve_cycle_budget(
            harness_id=harness_id,
            budget_config=budget_config,
            apply_default_iteration_cap=False,
        )
    )


def sweep_report_status(tracker: CycleBudgetTracker, runs: Sequence[Mapping[str, Any]]) -> str:
    """Resolve top-level eval sweep report status accounting for budget halts."""
    if tracker.halted:
        return "halted"
    return "ok" if runs else "needs_setup"


def assemble_eval_sweep_report(  # noqa: PLR0913
    *,
    tracker: CycleBudgetTracker,
    discovery: Mapping[str, Any],
    cases: Sequence[Mapping[str, Any]],
    runs: Sequence[Mapping[str, Any]],
    summary: Mapping[str, Any],
    selected_labels: Sequence[str],
    combined_variants: Sequence[tuple[str, str]],
    routing_feedback: Mapping[str, Any],
    all_recs: Sequence[str],
    explore_recs: Sequence[str],
    exploration_plan: Mapping[str, Any] | None,
    benchmark_summary: Mapping[str, Any] | None,
    passes: int,
    max_concurrency: int,
    elapsed_ms: int,
    safe_log: str | None,
) -> dict[str, Any]:
    """Assemble the standard eval_sweep report dictionary."""
    report: dict[str, Any] = {
        "status": sweep_report_status(tracker, runs),
        "halted": tracker.halted,
        "halt_reason": tracker.halt_reason,
        "budget_guardrails": tracker.snapshot(),
        "mode": "eval_sweep",
        "scope": discovery["scope"],
        "passes": int(passes),
        "max_concurrency": int(max_concurrency),
        "elapsed_ms": max(0, int(elapsed_ms)),
        "selected_slots": list(selected_labels),
        "variants": [f"{s}={u}" for s, u in combined_variants],
        "paused_slots": discovery["paused_slots"],
        "quarantined_slots": discovery.get("quarantined_slots", []),
        "skipped_slots": discovery["skipped_slots"],
        "skipped_duplicate_aliases": discovery.get("skipped_duplicate_aliases", []),
        "case_ids": [str(case["case_id"]) for case in cases],
        "total_runs": len(runs),
        "runs": list(runs),
        "summary": dict(summary),
        "routing_feedback": dict(routing_feedback),
        "recommendations": list(all_recs),
        "trajectory_log_path": safe_log,
        "feedback_output_path": None,
        "catalogs_mutated": False,
    }
    if exploration_plan is not None:
        report["exploration"] = {
            **exploration_plan,
            "onboarding_recommendations": list(explore_recs),
        }
    if benchmark_summary is not None:
        report["benchmark"] = dict(benchmark_summary)
    return report
