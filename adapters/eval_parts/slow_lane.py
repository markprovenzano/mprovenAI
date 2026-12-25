"""Catalog-driven slow-lane cloud isolation, wall-clock timeout clamping, and cooldowns."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from contextlib import AbstractContextManager, nullcontext
from typing import Any

from adapters.budget import CycleBudgetConfig, CycleBudgetTracker
from adapters.quota import shared_governor
from adapters.quota_parts.buckets import derive_bucket_key, is_loopback_endpoint

from .canary_eval import is_completed_canary_run
from .infra_faults import find_catalog_slot_entry, is_budget_exempt_infra_fault

CHECKER_INFRA_REPEAT_LIMIT = 2
PER_JOB_HALT_CONDITIONS: frozenset[str] = frozenset({"latency_cap_reached", "retry_cap_reached"})
SLOW_LANE_LATENCY_P95_MS = 2500
SLOW_LANE_TIMEOUT_SECONDS = 90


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


def is_slow_lane_slot(slot_entry: Mapping[str, Any] | None) -> bool:
    """Return True when a non-local catalog slot declares high latency or a long timeout."""
    if not isinstance(slot_entry, Mapping):
        return False
    if str(slot_entry.get("privacy_tier") or "").strip() == "local_only":
        return False
    ep = str(slot_entry.get("endpoint_url") or "").strip()
    if ep and is_loopback_endpoint(ep):
        return False
    p95 = slot_entry.get("latency_p95_ms")
    if (
        isinstance(p95, int | float)
        and not isinstance(p95, bool)
        and p95 >= SLOW_LANE_LATENCY_P95_MS
    ):
        return True
    timeout = slot_entry.get("timeout_seconds")
    return (
        isinstance(timeout, int | float)
        and not isinstance(timeout, bool)
        and timeout >= SLOW_LANE_TIMEOUT_SECONDS
    )


class SlowLaneGate:
    """Serialize in-flight jobs per high-latency cloud slot so sibling lanes stay fast."""

    def __init__(self, models_catalog: Any, local_slots: set[str] | None = None) -> None:
        self._models_catalog = models_catalog
        self._local_slots = set(local_slots or ())
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def is_slow_slot(self, slot_id: str) -> bool:
        """Return True when ``slot_id`` qualifies for per-slot slow-lane isolation."""
        clean = slot_id.strip()
        if not clean or clean in self._local_slots:
            return False
        return is_slow_lane_slot(find_catalog_slot_entry(self._models_catalog, clean))

    def slot_lock(self, slot_id: str) -> AbstractContextManager[Any]:
        """Return a per-slot lock for slow-lane cloud slots, or a no-op context otherwise."""
        clean = slot_id.strip()
        if not self.is_slow_slot(clean):
            return nullcontext()
        with self._guard:
            lock = self._locks.get(clean)
            if lock is None:
                lock = threading.Lock()
                self._locks[clean] = lock
            return lock


def _positive_float(value: Any) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
        return float(value)
    return None


def _base_timeout_seconds(
    ctx: Mapping[str, Any], tracker: CycleBudgetTracker | None, slot_id: str | None
) -> float | None:
    if (explicit := _positive_float(ctx.get("job_timeout_seconds"))) is not None:
        return explicit
    candidates: list[float] = []
    if (
        tracker is not None
        and tracker.config.max_latency_ms is not None
        and (lat_s := _positive_float(tracker.config.max_latency_ms / 1000.0)) is not None
    ):
        candidates.append(lat_s)
    entry = find_catalog_slot_entry(ctx.get("models_catalog"), slot_id) if slot_id else None
    if isinstance(entry, Mapping) and (slot_t := _positive_float(entry.get("timeout_seconds"))):
        candidates.append(slot_t)
    return min(candidates) if candidates else None


def effective_job_timeout_seconds(
    ctx: Mapping[str, Any],
    tracker: CycleBudgetTracker | None,
    *,
    slot_id: str | None = None,
) -> float | None:
    """Resolve per-job timeout clamped to catalog ``timeout_seconds`` and wall-clock budget."""
    base = _base_timeout_seconds(ctx, tracker, slot_id)
    remaining = tracker.remaining_wall_clock_seconds() if tracker is not None else None
    if remaining is None:
        return base
    if remaining <= 0.0:
        return 0.0
    return min(base, remaining) if base is not None else remaining


def clamp_role_timeout_override(
    overrides: Mapping[str, Any] | None,
    timeout_seconds: float | None,
) -> dict[str, Any] | None:
    """Attach a clamped integer ``timeout_seconds`` onto role overrides when bounded."""
    if timeout_seconds is None or timeout_seconds <= 0:
        return dict(overrides) if isinstance(overrides, Mapping) else None
    clamped = max(1, int(math.ceil(timeout_seconds)))
    merged = dict(overrides) if isinstance(overrides, Mapping) else {}
    existing = _positive_float(merged.get("timeout_seconds"))
    merged["timeout_seconds"] = min(int(existing), clamped) if existing is not None else clamped
    return merged


def _opt_str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _timeout_cooldown_target(
    slot_id: str, d_ovr: Mapping[str, Any] | None, ctx: Mapping[str, Any]
) -> tuple[Mapping[str, Any], str, str | None] | None:
    if slot_id in (ctx.get("local_slot_set") or set()):
        return None
    slot_entry = find_catalog_slot_entry(ctx.get("models_catalog"), slot_id)
    if slot_entry is None:
        return None
    ovr_ep = d_ovr.get("endpoint_url") if isinstance(d_ovr, Mapping) else None
    endpoint_url = _opt_str(ovr_ep) or _opt_str(slot_entry.get("endpoint_url"))
    if not endpoint_url or is_loopback_endpoint(endpoint_url):
        return None
    ovr_sec = d_ovr.get("secret_ref") if isinstance(d_ovr, Mapping) else None
    secret_ref = _opt_str(ovr_sec) or _opt_str(slot_entry.get("secret_ref"))
    return slot_entry, endpoint_url, secret_ref


def record_slot_timeout_cooldown(
    slot_id: str,
    d_ovr: Mapping[str, Any] | None,
    ctx: Mapping[str, Any],
) -> None:
    """Record a slot-scoped timeout cooldown on ``QuotaGovernor`` without slowing siblings."""
    target = _timeout_cooldown_target(slot_id, d_ovr, ctx)
    if target is None:
        return
    slot_entry, endpoint_url, secret_ref = target
    governor = ctx.get("quota_governor")
    active_gov = governor if governor is not None else shared_governor()
    if active_gov is None or active_gov.policy is None:
        return
    bucket_key = derive_bucket_key(
        provider=str(slot_entry.get("provider") or "").strip(),
        endpoint_url=endpoint_url,
        secret_ref=secret_ref,
        quota_bucket_key=_opt_str(slot_entry.get("quota_bucket_key")),
    )
    active_gov.record_slot_fault(
        bucket_key,
        slot_id,
        {"quota_source": "catalog_fallback", "pressure": True, "pressure_scope": "slot"},
        rpm_limit=slot_entry.get("rpm_limit"),
        tpm_limit=slot_entry.get("tpm_limit"),
    )


__all__ = [
    "CHECKER_INFRA_REPEAT_LIMIT",
    "PER_JOB_HALT_CONDITIONS",
    "SLOW_LANE_LATENCY_P95_MS",
    "SLOW_LANE_TIMEOUT_SECONDS",
    "CheckerHealth",
    "SlowLaneGate",
    "build_job_budget_tracker",
    "clamp_role_timeout_override",
    "effective_job_timeout_seconds",
    "invoke_with_job_timeout",
    "is_slow_lane_slot",
    "record_slot_timeout_cooldown",
    "replacement_checker",
    "rollup_job_budget",
]
