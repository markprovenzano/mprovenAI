"""Catalog-driven slow-lane cloud isolation, wall-clock timeout clamping, and cooldowns."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from typing import Any

from adapters.budget import CycleBudgetTracker
from adapters.quota import shared_governor
from adapters.quota_parts.buckets import derive_bucket_key, derive_pool_key, is_loopback_endpoint

from .infra_faults import find_catalog_slot_entry
from .job_budget_health import (
    CHECKER_INFRA_REPEAT_LIMIT,
    PER_JOB_HALT_CONDITIONS,
    CheckerHealth,
    build_job_budget_tracker,
    replacement_checker,
    rollup_job_budget,
    timeout_cooldown_key,
)
from .runtime_policy import EvalRuntimePolicy, load_eval_runtime_policy

_DEFAULT_RUNTIME_POLICY = load_eval_runtime_policy()
SLOW_LANE_LATENCY_P95_MS = int(_DEFAULT_RUNTIME_POLICY.slow_lane_latency_p95_ms)
SLOW_LANE_TIMEOUT_SECONDS = float(_DEFAULT_RUNTIME_POLICY.slow_lane_timeout_seconds)
LOCAL_COLD_LOAD_TIMEOUT_SECONDS = float(_DEFAULT_RUNTIME_POLICY.local_cold_load_timeout_seconds)


def invoke_with_job_timeout(
    fn: Callable[[], dict[str, Any]],
    *,
    timeout_seconds: float | None,
) -> tuple[dict[str, Any] | None, bool, int]:
    """Run one job call under a daemon-thread timeout without blocking interpreter exit."""
    started = time.monotonic()
    if timeout_seconds is None or timeout_seconds <= 0:
        return fn(), False, max(0, int((time.monotonic() - started) * 1000))
    outcome: dict[str, Any] = {}

    def _runner() -> None:
        try:
            outcome["result"] = fn()
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    worker = threading.Thread(target=_runner, name="mproven-eval-job-timeout", daemon=True)
    worker.start()
    worker.join(timeout=timeout_seconds)
    if worker.is_alive():
        return None, True, max(1, int(timeout_seconds * 1000))
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("result"), False, max(0, int((time.monotonic() - started) * 1000))


def is_local_loopback_slot(
    slot_entry: Mapping[str, Any] | None,
    *,
    slot_id: str | None = None,
    ctx: Mapping[str, Any] | None = None,
    role_overrides: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when a slot targets a local_only or loopback inference endpoint."""
    clean_id = (slot_id or "").strip()
    if isinstance(ctx, Mapping) and clean_id and clean_id in (ctx.get("local_slot_set") or set()):
        return True
    if (
        isinstance(slot_entry, Mapping)
        and str(slot_entry.get("privacy_tier") or "").strip() == "local_only"
    ):
        return True
    for raw_ep in (
        role_overrides.get("endpoint_url") if isinstance(role_overrides, Mapping) else None,
        (ctx.get("resolved_local_endpoints") or {}).get(clean_id)
        if isinstance(ctx, Mapping) and clean_id
        else None,
        slot_entry.get("endpoint_url") if isinstance(slot_entry, Mapping) else None,
    ):
        if isinstance(raw_ep, str) and raw_ep.strip() and is_loopback_endpoint(raw_ep.strip()):
            return True
    return False


def is_slow_lane_slot(
    slot_entry: Mapping[str, Any] | None,
    *,
    runtime_policy: EvalRuntimePolicy | None = None,
) -> bool:
    """Return True when a non-local catalog slot declares high latency or a long timeout."""
    if not isinstance(slot_entry, Mapping) or is_local_loopback_slot(slot_entry):
        return False
    pol = runtime_policy or load_eval_runtime_policy()
    p95 = slot_entry.get("latency_p95_ms")
    if (
        isinstance(p95, int | float)
        and not isinstance(p95, bool)
        and p95 >= pol.slow_lane_latency_p95_ms
    ):
        return True
    timeout = slot_entry.get("timeout_seconds")
    return (
        isinstance(timeout, int | float)
        and not isinstance(timeout, bool)
        and timeout >= pol.slow_lane_timeout_seconds
    )


class SlowLaneGate:
    """Serialize high-latency cloud slots and constrained-pool discovery/variant jobs."""

    def __init__(
        self,
        models_catalog: Any,
        local_slots: set[str] | None = None,
        constrained_pools: set[str] | None = None,
    ) -> None:
        self._models_catalog = models_catalog
        self._local_slots = set(local_slots or ())
        self._constrained_pools = set(constrained_pools or ())
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def _named_lock(self, key: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock
            return lock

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
        return self._named_lock(f"slot:{clean}")

    def job_lock(self, job: Mapping[str, Any]) -> AbstractContextManager[Any]:
        """Serialize slow-lane cloud slots and constrained-pool variant/discovery jobs."""
        clean = str(job.get("slot_id") or "").strip()
        if not clean or clean in self._local_slots:
            return nullcontext()
        is_variant = bool(
            job.get("is_exploration_variant")
            or str(job.get("upstream_model_override") or "").strip()
        )
        if is_variant and self._constrained_pools:
            entry = find_catalog_slot_entry(self._models_catalog, clean)
            if isinstance(entry, Mapping):
                pkey = derive_pool_key(
                    provider=str(entry.get("provider") or "").strip(),
                    endpoint_url=_opt_str(entry.get("endpoint_url")),
                    secret_ref=_opt_str(entry.get("secret_ref")),
                    quota_pool_key=_opt_str(entry.get("quota_pool_key")),
                )
                if pkey in self._constrained_pools:
                    return self._named_lock(f"pool:{pkey}")
        return self.slot_lock(clean)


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
    is_cold_load: bool = False,
    role_overrides: Mapping[str, Any] | None = None,
) -> float | None:
    """Resolve per-job timeout while keeping loopback local slots out of cloud clamping."""
    remaining = tracker.remaining_wall_clock_seconds() if tracker is not None else None
    if remaining is not None and remaining <= 0.0:
        return 0.0
    entry = find_catalog_slot_entry(ctx.get("models_catalog"), slot_id) if slot_id else None
    if is_local_loopback_slot(entry, slot_id=slot_id, ctx=ctx, role_overrides=role_overrides):
        slot_t = (
            _positive_float(entry.get("timeout_seconds")) if isinstance(entry, Mapping) else None
        )
        if is_cold_load:
            raw_pol = ctx.get("eval_runtime_policy")
            pol = raw_pol if isinstance(raw_pol, EvalRuntimePolicy) else load_eval_runtime_policy()
            return max(slot_t or 0.0, pol.local_cold_load_timeout_seconds)
        return slot_t
    base = _base_timeout_seconds(ctx, tracker, slot_id)
    if remaining is None:
        return base
    return min(base, remaining) if base is not None else remaining


def clamp_role_timeout_override(
    overrides: Mapping[str, Any] | None,
    timeout_seconds: float | None,
    *,
    allow_raise: bool = False,
) -> dict[str, Any] | None:
    """Attach a bounded integer ``timeout_seconds`` onto role overrides."""
    if timeout_seconds is None or timeout_seconds <= 0:
        return dict(overrides) if isinstance(overrides, Mapping) else None
    clamped = max(1, int(math.ceil(timeout_seconds)))
    merged = dict(overrides) if isinstance(overrides, Mapping) else {}
    existing = _positive_float(merged.get("timeout_seconds"))
    if existing is None:
        merged["timeout_seconds"] = clamped
    else:
        merged["timeout_seconds"] = (
            max(int(existing), clamped) if allow_raise else min(int(existing), clamped)
        )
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
    """Record a variant-scoped timeout cooldown on ``QuotaGovernor`` without slowing siblings."""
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
    ovr_up = _opt_str(d_ovr.get("upstream_model")) if isinstance(d_ovr, Mapping) else None
    fault_slot_id = timeout_cooldown_key(
        slot_id,
        ovr_up,
        base_upstream_model=_opt_str(slot_entry.get("upstream_model")),
    )
    active_gov.record_slot_fault(
        bucket_key,
        fault_slot_id,
        {"quota_source": "catalog_fallback", "pressure": True, "pressure_scope": "slot"},
        rpm_limit=slot_entry.get("rpm_limit"),
        tpm_limit=slot_entry.get("tpm_limit"),
    )


__all__ = [
    "CHECKER_INFRA_REPEAT_LIMIT",
    "LOCAL_COLD_LOAD_TIMEOUT_SECONDS",
    "PER_JOB_HALT_CONDITIONS",
    "SLOW_LANE_LATENCY_P95_MS",
    "SLOW_LANE_TIMEOUT_SECONDS",
    "CheckerHealth",
    "SlowLaneGate",
    "build_job_budget_tracker",
    "clamp_role_timeout_override",
    "effective_job_timeout_seconds",
    "invoke_with_job_timeout",
    "is_local_loopback_slot",
    "is_slow_lane_slot",
    "record_slot_timeout_cooldown",
    "replacement_checker",
    "rollup_job_budget",
    "timeout_cooldown_key",
]
