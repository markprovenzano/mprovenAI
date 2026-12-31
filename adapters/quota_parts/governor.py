"""Thread-safe AIMD quota and concurrency governor keyed by dynamic buckets."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.quota_parts.buckets import (
    BucketState,
    apply_bucket_observation,
    bucket_budget_delay,
    roll_bucket_window,
)
from adapters.quota_parts.headroom import (
    apply_aimd_concurrency_drop,
    compute_cooldown_detail,
    reserve_or_delay_permit,
)
from adapters.quota_parts.hooks import publish_quota_observation
from adapters.quota_parts.policy import AimdPolicy
from adapters.quota_parts.pools import (
    PoolCoordinator,
    PoolState,
    adapted_success_concurrency,
    header_reset_delay,
)
from adapters.quota_parts.rolling_window import (
    empty_admission_state,
    ensure_governor_pair,
    inspect_and_decay_admission,
)
from adapters.quota_parts.slot_faults import SlotFaultBook, pressure_scope, slot_fault_key
from adapters.quota_parts.state import (
    build_governor_status,
    persist_governor_state,
    restore_governor_state,
)
from adapters.quota_parts.windows import note_window_tokens

_PERMIT_POLL_SECONDS = 0.05


def is_quota_pressure(status_code: int | None, failure_id: str) -> bool:
    """Return True for shared rate limits and per-slot availability faults."""
    return pressure_scope(status_code, failure_id) is not None


def cooldown_seconds(observation: Mapping[str, Any], policy: AimdPolicy, now: float) -> float:
    """Resolve the cooldown delay from retry-after, a reset hint, or the catalog default."""
    return header_reset_delay(observation, policy, now)


class QuotaGovernor:
    """AIMD concurrency and catalog fallback pacing with atomic state reloads."""

    def __init__(
        self,
        policy: AimdPolicy | None,
        *,
        state_path: Path | None = None,
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], None] | None = None,
        trickle_enabled: bool = True,
    ) -> None:
        self._policy, self._state_path = policy, state_path
        self._clock, self._sleeper = clock or time.time, sleeper or time.sleep
        self._trickle_enabled = bool(trickle_enabled)
        self._cv = threading.Condition()
        self._buckets: dict[str, BucketState] = {}
        self._pools, self._slots = PoolCoordinator(), SlotFaultBook()
        self._load()

    @property
    def policy(self) -> AimdPolicy | None:
        """Return the catalog AIMD policy, or None when pacing is inactive."""
        return self._policy

    @property
    def state_path(self) -> Path | None:
        """Return the optional disk state path, or None when purely in-memory."""
        return self._state_path

    def now(self) -> float:
        """Return current governor clock epoch seconds."""
        return float(self._clock())

    def acquire(  # noqa: PLR0913
        self,
        bucket_key: str,
        *,
        rpm_limit: int | None,
        tpm_limit: int | None,
        daily_request_limit: int | None = None,
        quota_windows: Sequence[Any] | None = None,
        slot_id: str | None = None,
        pool_key: str | None = None,
    ) -> None:
        """Block until bucket, shared pool, trickle spacing, and slot cooldown permits open."""
        if self._policy is None:
            return
        with self._cv:
            args = (rpm_limit, tpm_limit, daily_request_limit, quota_windows, slot_id)
            bucket, pool = self._ensure_pair(bucket_key, pool_key, *args)
        while True:
            with self._cv:
                extra = self._slots.delay(bucket_key, slot_id, self._clock())
                if (delay := self._reserve_or_delay(bucket, pool, extra)) is None:
                    return
            if delay > 0:
                self._sleeper(delay)
            else:
                with self._cv:
                    self._cv.wait(timeout=_PERMIT_POLL_SECONDS)

    def release(self, bucket_key: str, *, pool_key: str | None = None) -> None:
        """Return one in-flight permit for ``bucket_key`` and its shared ``pool_key``."""
        with self._cv:
            if (bucket := self._buckets.get(bucket_key)) is not None:
                bucket.in_flight = max(0, bucket.in_flight - 1)
            if (pool := self._pools.get(pool_key)) is not None:
                pool.in_flight = max(0, pool.in_flight - 1)
            self._cv.notify_all()

    def cap_pool_concurrency(self, pool_key: str, max_concurrency: int = 1) -> None:
        """Cap shared pool concurrency (for example to 1 on free/quota-constrained pools)."""
        with self._cv:
            self._pools.set_concurrency_cap(pool_key, max_concurrency)
            self._cv.notify_all()

    def record_success(
        self, bucket_key: str, observation: Mapping[str, Any], **kw: Any
    ) -> dict[str, Any]:
        """Record a clean response and adapt bucket and shared pool concurrency."""
        return self._record(bucket_key, observation, pressure=False, **kw)

    def record_pressure(
        self, bucket_key: str, observation: Mapping[str, Any], **kw: Any
    ) -> dict[str, Any]:
        """Record shared 429 pressure, lower concurrency, and open bucket + pool cooldown."""
        return self._record(bucket_key, observation, pressure=True, **kw)

    def note_aimd_pressure(
        self, bucket_key: str, observation: Mapping[str, Any], **kw: Any
    ) -> dict[str, Any]:
        """Lower in-memory AIMD concurrency only; cooldown authority stays in UnifiedQuotaEngine."""
        stored = {**dict(observation), "pressure": True, "pressure_scope": "quota_engine"}
        if pool_key := kw.get("pool_key"):
            stored["pool_key"] = pool_key
        if self._policy is not None:
            with self._cv:
                keys = ("rpm_limit", "tpm_limit", "daily_request_limit", "quota_windows", "slot_id")
                bucket, pool = self._ensure_pair(bucket_key, pool_key, *(kw.get(k) for k in keys))
                apply_aimd_concurrency_drop(bucket, pool, self._policy)
                self._cv.notify_all()
        publish_quota_observation(stored)
        return stored

    def record_slot_fault(
        self,
        bucket_key: str,
        slot_id: str,
        observation: Mapping[str, Any],
        *,
        rpm_limit: int | None,
        tpm_limit: int | None,
    ) -> dict[str, Any]:
        """Cool down one slot after 503, unavailability, or timeout without slowing siblings."""
        stored = dict(observation)
        stored["pressure"] = True
        stored["pressure_scope"] = "slot"
        if self._policy is None:
            publish_quota_observation(stored)
            return stored
        with self._cv:
            now = self._clock()
            self._ensure(bucket_key, rpm_limit, tpm_limit)
            self._slots.note(bucket_key, slot_id, now + cooldown_seconds(stored, self._policy, now))
            self._persist()
            self._cv.notify_all()
        publish_quota_observation(stored)
        return stored

    def add_tokens(self, bucket_key: str, tokens: int, *, pool_key: str | None = None) -> None:
        """Account completion tokens against the active minute window for bucket and pool."""
        if tokens <= 0 or self._policy is None:
            return
        now = self._clock()
        with self._cv:
            bucket = self._buckets.get(bucket_key)
            updated = False
            if bucket is not None and bucket.quota_source != "provider_header":
                roll_bucket_window(bucket, now)
                bucket.tokens_used += tokens
                note_window_tokens(bucket.windows, tokens, now)
                updated = True
            if pool_key and self._pools.get(pool_key) is not None:
                self._pools.add_tokens(pool_key, tokens, now)
                updated = True
            if updated:
                self._persist()

    def peek_cooldown_detail(
        self, bucket_key: str, *, slot_id: str | None = None, pool_key: str | None = None
    ) -> tuple[float, str, str]:
        """Return ``(remaining_seconds, key, scope)`` separating pool/429 from slot timeouts."""
        if self._policy is None:
            return 0.0, "", ""
        now = self._clock()
        with self._cv:
            b, p = self._buckets.get(bucket_key), self._pools.get(pool_key)
            s_cool = self._slots.delay(bucket_key, slot_id, now)
        return compute_cooldown_detail(
            b,
            p,
            s_cool,
            bucket_key=bucket_key,
            pool_key=pool_key,
            slot_fault_key_val=slot_fault_key(bucket_key, slot_id or ""),
            now=now,
        )

    def inspect_admission_state(
        self, bucket_key: str, *, slot_id: str | None = None, pool_key: str | None = None, **kw: Any
    ) -> dict[str, Any]:
        """Decay stale locks and return cooldown, quota_source, and headroom details."""
        if self._policy is None:
            return empty_admission_state()
        now = self._clock()
        with self._cv:
            b, p = self._buckets.get(bucket_key), self._pools.get(pool_key)
            s_cool = self._slots.delay(bucket_key, slot_id, now)
            fkey = slot_fault_key(bucket_key, slot_id or "")
            detail, changed = inspect_and_decay_admission(
                b,
                p,
                s_cool,
                bucket_key=bucket_key,
                pool_key=pool_key,
                slot_fault_key_val=fkey,
                now=now,
                **kw,
            )
            if changed:
                self._persist()
                self._cv.notify_all()
        return detail

    def peek_cooldown_seconds(
        self, bucket_key: str, *, slot_id: str | None = None, pool_key: str | None = None
    ) -> float:
        """Return open bucket, shared-pool, or slot cooldown seconds without sleeping."""
        return self.peek_cooldown_detail(bucket_key, slot_id=slot_id, pool_key=pool_key)[0]

    def status(self) -> dict[str, Any]:
        """Return a compact, public snapshot of active buckets, pools, and cooldowns."""
        now = self._clock()
        with self._cv:
            return build_governor_status(self._buckets, self._pools, self._slots, now)

    def _record(  # noqa: PLR0913
        self,
        bucket_key: str,
        observation: Mapping[str, Any],
        *,
        pressure: bool,
        rpm_limit: int | None,
        tpm_limit: int | None,
        daily_request_limit: int | None = None,
        quota_windows: Sequence[Any] | None = None,
        slot_id: str | None = None,
        pool_key: str | None = None,
    ) -> dict[str, Any]:
        stored = dict(observation)
        stored["pressure"] = pressure
        if pool_key:
            stored["pool_key"] = pool_key
        if self._policy is None:
            publish_quota_observation(stored)
            return stored
        with self._cv:
            now = self._clock()
            args = (rpm_limit, tpm_limit, daily_request_limit, quota_windows, slot_id)
            bucket, pool = self._ensure_pair(bucket_key, pool_key, *args)
            apply_bucket_observation(
                bucket,
                stored,
                self._policy,
                now,
                pressure=pressure,
                cooldown_fn=cooldown_seconds,
                success_concurrency_fn=adapted_success_concurrency,
            )
            if pool is not None:
                self._pools.apply_observation(pool, stored, self._policy, now, pressure=pressure)
            self._persist()
            self._cv.notify_all()
        publish_quota_observation(stored)
        return stored

    def _ensure_pair(
        self, bucket_key: str, pool_key: str | None, *args: Any
    ) -> tuple[BucketState, PoolState | None]:
        rpm_limit, tpm_limit, daily_request_limit, quota_windows, slot_id = args
        return ensure_governor_pair(
            self._buckets,
            self._pools,
            bucket_key=bucket_key,
            pool_key=pool_key,
            policy=self._policy,
            now=self._clock(),
            rpm_limit=rpm_limit,
            tpm_limit=tpm_limit,
            daily_request_limit=daily_request_limit,
            quota_windows=quota_windows,
            slot_id=slot_id,
        )

    def _ensure(self, bucket_key: str, rpm_limit: int | None, tpm_limit: int | None) -> BucketState:
        return self._ensure_pair(bucket_key, None, rpm_limit, tpm_limit, None, None, None)[0]

    def _reserve_or_delay(
        self, bucket: BucketState, pool: PoolState | None = None, extra_delay: float = 0.0
    ) -> float | None:
        now = self._clock()
        pool_d = self._pools.delay(pool, now) if pool is not None else 0.0
        can_p = pool is None or self._pools.can_reserve(pool)
        return reserve_or_delay_permit(
            bucket,
            pool,
            now=now,
            bucket_delay=bucket_budget_delay(bucket, now),
            pool_delay=pool_d,
            extra_delay=extra_delay,
            can_reserve_pool=can_p,
            trickle_enabled=self._trickle_enabled,
        )

    def _persist(self) -> None:
        if self._state_path is not None:
            persist_governor_state(self._state_path, self._buckets, self._pools, self._slots)

    def _load(self) -> None:
        if self._policy is not None and self._state_path is not None:
            min_c = self._policy.min_concurrency
            self._buckets = restore_governor_state(
                self._state_path, self._pools, self._slots, min_c, now=self._clock()
            )
