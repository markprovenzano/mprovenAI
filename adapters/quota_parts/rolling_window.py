"""Rolling per-slot latency/timeout window and stale-cooldown decay helpers."""

from __future__ import annotations

import math
import threading
from collections import deque
from dataclasses import dataclass
from typing import Any

from adapters.quota_parts.admission_policy import AdmissionPolicy, load_admission_policy
from adapters.quota_parts.cooldown_decay import decay_pair_cooldowns
from adapters.quota_parts.headroom import compute_cooldown_detail

_MS_PER_SECOND = 1000.0


def _nonneg_float(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or float(value) < 0:
        return 0.0
    return float(value)


@dataclass(frozen=True)
class OutcomeSample:
    """One compact rolling outcome observation for adaptive timeout and concurrency pacing."""

    latency_ms: int
    timed_out: bool
    failed: bool
    status_code: int | None
    timestamp: float


class RollingOutcomeWindow:
    """Thread-safe per-slot rolling latency and timeout tracker."""

    def __init__(self, *, window_size: int = 20) -> None:
        self._window_size = max(1, int(window_size))
        self._lock = threading.Lock()
        self._samples: dict[str, deque[OutcomeSample]] = {}

    def record(  # noqa: PLR0913
        self,
        slot_id: str,
        *,
        latency_ms: int,
        timed_out: bool,
        failed: bool,
        status_code: int | None = None,
        timestamp: float = 0.0,
    ) -> None:
        """Append one executed outcome sample onto the slot's rolling window."""
        clean = slot_id.strip()
        if not clean:
            return
        sample = OutcomeSample(
            latency_ms=max(0, int(latency_ms)),
            timed_out=bool(timed_out),
            failed=bool(failed),
            status_code=status_code if isinstance(status_code, int) else None,
            timestamp=float(timestamp),
        )
        with self._lock:
            buf = self._samples.get(clean)
            if buf is None:
                buf = deque(maxlen=self._window_size)
                self._samples[clean] = buf
            buf.append(sample)

    def sample_count(self, slot_id: str) -> int:
        """Return number of rolling samples recorded for ``slot_id``."""
        with self._lock:
            buf = self._samples.get(slot_id.strip())
            return len(buf) if buf is not None else 0

    def p95_latency_ms(self, slot_id: str) -> float | None:
        """Return rolling 95th-percentile positive latency in milliseconds, or None."""
        with self._lock:
            buf = self._samples.get(slot_id.strip())
            lats = sorted(s.latency_ms for s in buf if s.latency_ms > 0) if buf else []
        if not lats:
            return None
        idx = min(len(lats) - 1, max(0, math.ceil(0.95 * len(lats)) - 1))
        return float(lats[idx])

    def timeout_rate(self, slot_id: str) -> float:
        """Return fraction of rolling samples that timed out for ``slot_id``."""
        with self._lock:
            buf = self._samples.get(slot_id.strip())
            if not buf:
                return 0.0
            return round(sum(1 for s in buf if s.timed_out) / float(len(buf)), 4)

    def adaptive_timeout_seconds(  # noqa: PLR0913
        self,
        slot_id: str,
        *,
        base_timeout: float | None,
        is_cold_load: bool = False,
        cold_load_timeout: float | None = None,
        policy: AdmissionPolicy | None = None,
    ) -> float | None:
        """Compute dynamic per-slot timeout from rolling P95 and timeout rate."""
        pol = policy or load_admission_policy()
        p95, t_rate = self.p95_latency_ms(slot_id), self.timeout_rate(slot_id)
        derived: float | None = None
        if p95 is not None:
            headroom = (p95 / _MS_PER_SECOND) * pol.p95_timeout_headroom_multiplier
            if t_rate >= pol.timeout_rate_degrade_threshold:
                headroom *= pol.p95_timeout_headroom_multiplier
            derived = max(
                pol.min_adaptive_timeout_seconds,
                min(pol.max_adaptive_timeout_seconds, round(headroom, 3)),
            )
        candidate: float | None
        if base_timeout is not None and base_timeout > 0:
            candidate = max(float(base_timeout), derived) if derived is not None else base_timeout
            candidate = min(
                max(float(base_timeout), pol.max_adaptive_timeout_seconds), float(candidate)
            )
        else:
            candidate = derived
        if is_cold_load and cold_load_timeout is not None and cold_load_timeout > 0:
            return max(float(cold_load_timeout), float(candidate or 0.0))
        return candidate

    def adaptive_concurrency(
        self, slot_id: str, *, base_concurrency: int, policy: AdmissionPolicy | None = None
    ) -> int:
        """Reduce per-slot concurrency dynamically when rolling timeout rate breaches threshold."""
        pol = policy or load_admission_policy()
        base = max(1, int(base_concurrency))
        if self.timeout_rate(slot_id) >= pol.timeout_rate_degrade_threshold:
            return max(1, math.floor(base * 0.5))
        return base

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """Return compact rolling P95 and timeout-rate telemetry per slot."""
        with self._lock:
            keys = sorted(self._samples)
        return {
            sid: {
                "samples": self.sample_count(sid),
                "p95_latency_ms": self.p95_latency_ms(sid),
                "timeout_rate": self.timeout_rate(sid),
            }
            for sid in keys
        }


def decay_pair_stale_cooldowns(  # noqa: PLR0913
    bucket: Any,
    pool: Any,
    *,
    now: float,
    max_single_429_seconds: float | None = None,
    multi_429_max_lockout_seconds: float | None = None,
    daily_quota_reprobe_interval_seconds: float | None = None,
    stale_header_grace_seconds: float | None = None,
    daily_scope: str = "daily_quota_cap",
    admission_policy: AdmissionPolicy | None = None,
) -> bool:
    """Honor live provider-header waits and decay headerless 429/daily locks across bucket/pool."""
    changed, _reprobe = decay_pair_cooldowns(
        bucket,
        pool,
        now=now,
        policy=admission_policy,
        single_429_max_lockout_seconds=max_single_429_seconds,
        multi_429_max_lockout_seconds=multi_429_max_lockout_seconds,
        daily_quota_reprobe_interval_seconds=daily_quota_reprobe_interval_seconds,
        stale_header_grace_seconds=stale_header_grace_seconds,
        daily_scope=daily_scope,
    )
    return changed


def build_slot_inspection(  # noqa: PLR0913
    bucket: Any,
    pool: Any,
    slot_cool: float,
    *,
    bucket_key: str,
    pool_key: str | None,
    slot_fault_key_val: str,
    now: float,
) -> dict[str, Any]:
    """Assemble live cooldown, header provenance, and lease details for pre-dispatch admission."""
    rem, ckey, scope = compute_cooldown_detail(
        bucket,
        pool,
        slot_cool,
        bucket_key=bucket_key,
        pool_key=pool_key,
        slot_fault_key_val=slot_fault_key_val,
        now=now,
    )
    src_obj = pool if pool is not None and pool.quota_source == "provider_header" else bucket
    qsrc = str(getattr(src_obj, "quota_source", "") or "catalog_fallback")
    return {
        "remaining_seconds": rem,
        "cooling_key": ckey,
        "scope": scope,
        "quota_source": qsrc,
        "consecutive_pressure": max(
            int(getattr(bucket, "consecutive_pressure", 0) or 0),
            int(getattr(pool, "consecutive_pressure", 0) or 0),
        ),
        "remaining_requests": getattr(src_obj, "remaining_requests", None),
        "remaining_tokens": getattr(src_obj, "remaining_tokens", None),
        "in_flight": max(
            int(getattr(bucket, "in_flight", 0) or 0),
            int(getattr(pool, "in_flight", 0) or 0),
        ),
    }


def inspect_and_decay_admission(  # noqa: PLR0913
    bucket: Any,
    pool: Any,
    slot_cool: float,
    *,
    bucket_key: str,
    pool_key: str | None,
    slot_fault_key_val: str,
    now: float,
    max_single_429_seconds: float | None = None,
    multi_429_max_lockout_seconds: float | None = None,
    daily_quota_reprobe_interval_seconds: float | None = None,
    stale_header_grace_seconds: float | None = None,
    daily_scope: str = "daily_quota_cap",
    admission_policy: AdmissionPolicy | None = None,
) -> tuple[dict[str, Any], bool]:
    """Honor live provider-header waits, decay headerless locks, and build admission state."""
    changed, expired_pressure = decay_pair_cooldowns(
        bucket,
        pool,
        now=now,
        policy=admission_policy,
        single_429_max_lockout_seconds=max_single_429_seconds,
        multi_429_max_lockout_seconds=multi_429_max_lockout_seconds,
        daily_quota_reprobe_interval_seconds=daily_quota_reprobe_interval_seconds,
        stale_header_grace_seconds=stale_header_grace_seconds,
        daily_scope=daily_scope,
    )
    detail = build_slot_inspection(
        bucket,
        pool,
        slot_cool,
        bucket_key=bucket_key,
        pool_key=pool_key,
        slot_fault_key_val=slot_fault_key_val,
        now=now,
    )
    detail["reprobe_required"] = bool(expired_pressure and detail["remaining_seconds"] <= 0.0)
    detail["reprobe_key"] = (pool_key or bucket_key) if detail["reprobe_required"] else ""
    return detail, changed


def ensure_governor_pair(  # noqa: PLR0913
    buckets: dict[str, Any],
    pools: Any,
    *,
    bucket_key: str,
    pool_key: str | None,
    policy: Any,
    now: float,
    rpm_limit: int | None,
    tpm_limit: int | None,
    daily_request_limit: int | None,
    quota_windows: Any,
    slot_id: str | None,
) -> tuple[Any, Any]:
    """Ensure both bucket and optional shared pool state exist for ``QuotaGovernor``."""
    from adapters.quota_parts.buckets import BucketState, ensure_bucket_state  # noqa: PLC0415

    if policy is None:
        return BucketState(concurrency=0), None
    bucket = ensure_bucket_state(
        buckets,
        bucket_key,
        policy=policy,
        now=now,
        rpm_limit=rpm_limit,
        tpm_limit=tpm_limit,
        daily_request_limit=daily_request_limit,
        quota_windows=quota_windows,
    )
    if not pool_key:
        return bucket, None
    pool = pools.ensure(
        pool_key,
        policy=policy,
        now=now,
        rpm_limit=rpm_limit,
        tpm_limit=tpm_limit,
        daily_request_limit=daily_request_limit,
        quota_windows=quota_windows,
        slot_id=slot_id,
    )
    return bucket, pool


def empty_admission_state() -> dict[str, Any]:
    """Return neutral admission inspection payload when governor policy is inactive."""
    return {
        "remaining_seconds": 0.0,
        "cooling_key": "",
        "scope": "",
        "quota_source": "catalog_fallback",
    }


__all__ = [
    "OutcomeSample",
    "RollingOutcomeWindow",
    "build_slot_inspection",
    "decay_pair_stale_cooldowns",
    "empty_admission_state",
    "ensure_governor_pair",
    "inspect_and_decay_admission",
]
