"""In-sweep terminal-fault short-circuiting, per-job timeout helpers, and trace enrichment."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from pathlib import Path
from typing import Any

from adapters.budget import CycleBudgetTracker
from adapters.eval_parts.explore_state import (
    clear_degraded_cooldown,
    load_explore_state,
    record_degraded_cooldown,
    resolve_explore_state_path,
    save_explore_state,
)
from adapters.model_check_parts.gate_loop import _resolve_loop_harness_profile
from adapters.model_check_parts.telemetry_log import (
    append_trajectory_jsonl,
    validate_and_redact_trajectory,
)
from mprovenAI.harness.runtime_policy import build_trajectory_record

SHORT_CIRCUIT_FAULT_CLASSES: frozenset[str] = frozenset(
    {"UPSTREAM_PROVIDER_FAULT", "UPSTREAM_MODEL_DEPRECATED", "UPSTREAM_ACCESS_GATE"}
)


class SlotFaultShortCircuit:
    """Thread-safe in-sweep short-circuit tracker for degraded, deprecated, or billing slots."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tripped: dict[str, str] = {}
        self._skipped_counts: dict[str, int] = {}

    def target_key(self, job: Mapping[str, Any]) -> str:
        """Return canonical per-target key distinguishing base slots from variant overrides."""
        display = str(job.get("display_slot_id") or job.get("slot_id") or "").strip()
        return display

    def is_tripped(self, job: Mapping[str, Any]) -> bool:
        """Return True when this slot/variant already hit a terminal fault in this sweep."""
        key = self.target_key(job)
        with self._lock:
            return key in self._tripped

    def note_skipped(self, job: Mapping[str, Any]) -> None:
        """Increment skipped-job counter for an already short-circuited slot/variant."""
        key = self.target_key(job)
        with self._lock:
            self._skipped_counts[key] = self._skipped_counts.get(key, 0) + 1

    def maybe_trip_from_metric(self, job: Mapping[str, Any], metric: Mapping[str, Any]) -> bool:
        """Short-circuit remaining sweep cases when a terminal upstream/billing fault occurs."""
        reason = _terminal_short_circuit_reason(metric)
        if not reason:
            return False
        key = self.target_key(job)
        if not key:
            return False
        with self._lock:
            self._tripped[key] = reason
        return True

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """Return redacted summary of short-circuited targets and saved calls."""
        with self._lock:
            return {
                key: {"reason": reason, "skipped_jobs": self._skipped_counts.get(key, 0)}
                for key, reason in sorted(self._tripped.items())
            }


def _terminal_short_circuit_reason(metric: Mapping[str, Any]) -> str | None:
    if metric.get("fault_owner") == "checker" or metric.get("checker_infra"):
        return None
    fc = str(metric.get("fault_class") or "").strip().upper()
    if fc in SHORT_CIRCUIT_FAULT_CLASSES:
        return fc
    reason = str(metric.get("failure_reason") or "").strip()
    if metric.get("billing_required") or reason == "billing_required":
        return "BILLING_REQUIRED"
    if reason == "access_gated":
        return "UPSTREAM_ACCESS_GATE"
    return "UPSTREAM_MODEL_DEPRECATED" if metric.get("dead_model") else None


def invoke_with_job_timeout(
    fn: Callable[[], dict[str, Any]],
    *,
    timeout_seconds: float | None,
) -> tuple[dict[str, Any] | None, bool, int]:
    """Run one job call under an isolated per-job timeout without halting sibling slots."""
    started = time.monotonic()
    if timeout_seconds is None or timeout_seconds <= 0:
        return fn(), False, max(0, int((time.monotonic() - started) * 1000))
    worker = ThreadPoolExecutor(max_workers=1)
    future = worker.submit(fn)
    try:
        result = future.result(timeout=timeout_seconds)
        worker.shutdown(wait=False)
        return result, False, max(0, int((time.monotonic() - started) * 1000))
    except FuturesTimeoutError:
        future.cancel()
        worker.shutdown(wait=False)
        return None, True, max(1, int(timeout_seconds * 1000))


def build_timeout_metric(job: Mapping[str, Any], elapsed_ms: int) -> dict[str, Any]:
    """Build a structured single-job timeout metric isolating the slow call from sibling slots."""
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
        "latency_ms": max(1, int(elapsed_ms)),
        "input_tokens": 0,
        "output_tokens": 0,
        "thinking_tokens": 0,
        "rate_limited": False,
        "billing_required": False,
        "dead_model": False,
        "transient_error": True,
        "checker_infra": False,
        "job_timed_out": True,
        "failure_reason": "provider_timeout",
        "fault_class": None,
        "fault_attribution": None,
        "last_http_status": None,
        "last_error_reason": f"Per-job latency timeout exceeded ({elapsed_ms}ms).",
        "reward_signal": -1.0,
        "estimated_cost_usd": 0.0,
        "is_exploration_variant": bool(job.get("is_exploration_variant", False)),
    }


def _extract_case_skills(case: Mapping[str, Any], metric: Mapping[str, Any]) -> list[str]:
    raw_skills = case.get("skill_ids") or metric.get("skill_ids")
    if isinstance(raw_skills, Sequence) and not isinstance(raw_skills, str | bytes):
        return [str(s).strip() for s in raw_skills if str(s).strip()]
    single = case.get("skill_id")
    return [str(single).strip()] if isinstance(single, str) and single.strip() else []


def _build_skill_lift_payload(
    canary: Mapping[str, Any], pair_meta: Mapping[str, Any] | None
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "canary_mode": str(canary.get("canary_mode") or "baseline"),
        "canary_label": str(canary.get("canary_label") or "clean"),
        "expected_verdict": str(canary.get("expected_verdict") or "approved"),
        "observed_verdict": str(canary.get("observed_verdict") or "unparsed"),
        "defect_caught": bool(canary.get("defect_caught", False)),
        "false_positive": bool(canary.get("false_positive", False)),
        "rubber_stamped": bool(canary.get("rubber_stamped", False)),
        "defect_taxonomy": [
            str(t).strip() for t in (canary.get("defect_taxonomy") or ()) if str(t).strip()
        ],
    }
    if isinstance(pair_meta, Mapping):
        for field in (
            "base_case_id",
            "pair_completed",
            "skill_lift_delta",
            "incomplete_pair_rate",
            "balanced_score",
            "false_positive_rate",
            "latency_delta_ms",
            "token_delta",
        ):
            if field in pair_meta and pair_meta[field] is not None:
                payload[field] = pair_meta[field]
    return payload


def enrich_trajectory_for_case(
    traj: Mapping[str, Any],
    case: Mapping[str, Any],
    metric: Mapping[str, Any],
    *,
    pair_meta: Mapping[str, Any] | None = None,
    panel_provider_diversity: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Attach role, skill, canary skill-lift, diversity, and version provenance onto a trace."""
    enriched = dict(traj)
    for key in ("role_id", "input_format_id", "output_format_id"):
        val = case.get(key) or metric.get(key)
        if isinstance(val, str) and val.strip():
            enriched[key] = val.strip()
    if skills := _extract_case_skills(case, metric):
        enriched["skill_ids"] = skills
    if isinstance((canary := metric.get("canary_grade")), Mapping):
        enriched["skill_lift_telemetry"] = _build_skill_lift_payload(canary, pair_meta)
    if isinstance(panel_provider_diversity, Mapping):
        enriched["panel_provider_diversity"] = dict(panel_provider_diversity)
    if isinstance((vp := metric.get("version_provenance")), Mapping):
        enriched["version_provenance"] = dict(vp)
    return enriched


def _model_provider_maps(models_catalog: Any) -> tuple[dict[str, str], dict[str, str]]:
    raw_models = (
        models_catalog.get("models", [])
        if isinstance(models_catalog, Mapping)
        else (list(models_catalog) if isinstance(models_catalog, Sequence) else [])
    )
    prov_by_slot: dict[str, str] = {}
    up_by_slot: dict[str, str] = {}
    for entry in raw_models:
        if isinstance(entry, Mapping) and (mid := str(entry.get("model_id") or "").strip()):
            prov_by_slot[mid] = str(entry.get("provider") or "").strip()
            up_by_slot[mid] = str(entry.get("upstream_model") or "").strip()
    return prov_by_slot, up_by_slot


def _sync_single_run_cooldown(
    run: Mapping[str, Any],
    state: dict[str, Any],
    prov_by_slot: Mapping[str, str],
    up_by_slot: Mapping[str, str],
    now: float | None,
) -> tuple[bool, dict[str, str] | None]:
    if run.get("fault_owner") == "checker" or run.get("checker_infra"):
        return False, None
    base_slot = str(run.get("base_slot_id") or run.get("slot_id") or "").strip()
    prov = prov_by_slot.get(base_slot, "")
    up = str(
        run.get("upstream_model_override")
        or run.get("upstream_model")
        or up_by_slot.get(base_slot, "")
    ).strip()
    if not prov or not up:
        return False, None
    fc = str(run.get("fault_class") or "").strip().upper()
    if fc in {"UPSTREAM_PROVIDER_FAULT", "UPSTREAM_ACCESS_GATE"}:
        reason = str(run.get("last_error_reason") or run.get("failure_reason") or "")
        if record_degraded_cooldown(
            state, provider=prov, upstream_model=up, reason=reason, fault_class=fc, now=now
        ):
            return True, {"provider": prov, "upstream_model": up, "fault_class": fc}
    elif str(run.get("status") or "") == "ok" and clear_degraded_cooldown(
        state, provider=prov, upstream_model=up
    ):
        return True, None
    return False, None


def sync_degraded_cooldowns_from_runs(
    runs: Sequence[Mapping[str, Any]],
    *,
    models_catalog: Any,
    explore_state_path: Path | str | None = None,
    workspace_root: Path | None = None,
    now: float | None = None,
) -> list[dict[str, str]]:
    """Persist 24h degraded cooldowns for ``UPSTREAM_PROVIDER_FAULT`` and clear recovered ones."""
    path = resolve_explore_state_path(explore_state_path, workspace_root=workspace_root)
    if path is None:
        return []
    prov_by_slot, up_by_slot = _model_provider_maps(models_catalog)
    state = load_explore_state(path)
    changed = False
    recorded: list[dict[str, str]] = []
    for run in runs:
        did_change, rec = _sync_single_run_cooldown(run, state, prov_by_slot, up_by_slot, now)
        changed = changed or did_change
        if rec is not None:
            recorded.append(rec)
    if changed:
        save_explore_state(path, state)
    return recorded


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
    validated = validate_and_redact_trajectory(record)
    with log_lock:
        append_trajectory_jsonl(log_path, validated, catalogs_dir=ctx.get("catalogs_dir"))


def resolve_job_timeout_seconds(
    ctx: Mapping[str, Any], tracker: CycleBudgetTracker | None
) -> float | None:
    """Resolve isolated per-job timeout seconds from explicit option or max_latency_ms."""
    explicit = ctx.get("job_timeout_seconds")
    if isinstance(explicit, int | float) and not isinstance(explicit, bool) and explicit > 0:
        return float(explicit)
    if tracker is not None and tracker.config.max_latency_ms is not None:
        ms = int(tracker.config.max_latency_ms)
        if ms > 0:
            return ms / 1000.0
    return None


__all__ = [
    "SHORT_CIRCUIT_FAULT_CLASSES",
    "SlotFaultShortCircuit",
    "append_sweep_halt_trace",
    "build_timeout_metric",
    "enrich_trajectory_for_case",
    "invoke_with_job_timeout",
    "resolve_job_timeout_seconds",
    "sync_degraded_cooldowns_from_runs",
]
