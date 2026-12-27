"""Per-job budget tracker isolation and rotated checker health tracking."""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from typing import Any

from adapters.budget import CycleBudgetConfig, CycleBudgetTracker

from .canary_eval import is_completed_canary_run
from .infra_faults import is_budget_exempt_infra_fault
from .runtime_policy import load_eval_runtime_policy

CHECKER_INFRA_REPEAT_LIMIT = int(load_eval_runtime_policy().checker_infra_repeat_limit)
PER_JOB_HALT_CONDITIONS: frozenset[str] = frozenset({"latency_cap_reached", "retry_cap_reached"})


def timeout_cooldown_key(
    slot_id: str,
    upstream_model: str | None = None,
    *,
    base_upstream_model: str | None = None,
) -> str:
    """Return a variant-scoped timeout cooldown key isolating variants from base slots."""
    clean_slot = slot_id.strip()
    if not clean_slot:
        return ""
    clean_up = (upstream_model or "").strip()
    clean_base = (base_upstream_model or "").strip()
    if clean_up and clean_up != clean_base:
        return f"{clean_slot}@{clean_up}"
    return clean_slot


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
    reason = str(metric.get("failure_reason") or "").strip()
    is_cooling_skip = (
        bool(metric.get("skipped_pool_cooling"))
        or bool(metric.get("skipped_slot_timeout_cooling"))
        or bool(metric.get("skipped_variant_quarantined"))
        or reason
        in {
            "skipped_pool_cooling",
            "skipped_slot_timeout_cooling",
            "skipped_variant_quarantined",
        }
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


__all__ = [
    "CHECKER_INFRA_REPEAT_LIMIT",
    "PER_JOB_HALT_CONDITIONS",
    "CheckerHealth",
    "build_job_budget_tracker",
    "replacement_checker",
    "rollup_job_budget",
    "timeout_cooldown_key",
]
