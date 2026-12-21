"""Thread-safe AIMD quota and concurrency governor keyed by dynamic buckets."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from adapters.quota_parts.buckets import (
    BucketState,
    apply_bucket_observation,
    bucket_budget_delay,
    roll_bucket_window,
)
from adapters.quota_parts.hooks import publish_quota_observation
from adapters.quota_parts.policy import AimdPolicy
from adapters.quota_parts.pools import (
    PoolCoordinator,
    PoolState,
    adapted_success_concurrency,
    header_reset_delay,
)
from adapters.quota_parts.slot_faults import SlotFaultBook, pressure_scope
from adapters.quota_parts.state import (
    atomic_write_quota_state,
    bucket_from_stored,
    load_quota_state,
    persisted_bucket,
)

SECONDS_PER_MINUTE = 60.0
_UNIX_TIMESTAMP_FLOOR = 1_000_000_000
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
        state_path: Path,
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], None] | None = None,
    ) -> None:
        self._policy = policy
        self._state_path = state_path
        self._clock = clock or time.time
        self._sleeper = sleeper or time.sleep
        self._cv = threading.Condition()
        self._buckets: dict[str, BucketState] = {}
        self._pools = PoolCoordinator()
        self._slots = SlotFaultBook()
        self._load()

    @property
    def policy(self) -> AimdPolicy | None:
        """Return the catalog AIMD policy, or None when pacing is inactive."""
        return self._policy

    def acquire(  # noqa: PLR0913
        self,
        bucket_key: str,
        *,
        rpm_limit: int | None,
        tpm_limit: int | None,
        slot_id: str | None = None,
        pool_key: str | None = None,
    ) -> None:
        """Block until bucket, shared pool, and slot cooldown permits are open."""
        if self._policy is None:
            return
        with self._cv:
            bucket = self._ensure(bucket_key, rpm_limit, tpm_limit)
            pool = self._ensure_pool(pool_key, rpm_limit, tpm_limit, slot_id)
        while True:
            with self._cv:
                extra = self._slots.delay(bucket_key, slot_id, self._clock())
                delay = self._reserve_or_delay(bucket, pool, extra)
                if delay is None:
                    return
            if delay > 0:
                self._sleeper(delay)
            else:
                with self._cv:
                    self._cv.wait(timeout=_PERMIT_POLL_SECONDS)

    def release(self, bucket_key: str, *, pool_key: str | None = None) -> None:
        """Return one in-flight permit for ``bucket_key`` and its shared ``pool_key``."""
        with self._cv:
            bucket = self._buckets.get(bucket_key)
            if bucket is not None:
                bucket.in_flight = max(0, bucket.in_flight - 1)
            pool = self._pools.get(pool_key)
            if pool is not None:
                pool.in_flight = max(0, pool.in_flight - 1)
            self._cv.notify_all()

    def record_success(  # noqa: PLR0913
        self,
        bucket_key: str,
        observation: Mapping[str, Any],
        *,
        rpm_limit: int | None,
        tpm_limit: int | None,
        slot_id: str | None = None,
        pool_key: str | None = None,
    ) -> dict[str, Any]:
        """Record a clean response and adapt bucket and shared pool concurrency."""
        return self._record(
            bucket_key,
            observation,
            pressure=False,
            rpm_limit=rpm_limit,
            tpm_limit=tpm_limit,
            slot_id=slot_id,
            pool_key=pool_key,
        )

    def record_pressure(  # noqa: PLR0913
        self,
        bucket_key: str,
        observation: Mapping[str, Any],
        *,
        rpm_limit: int | None,
        tpm_limit: int | None,
        slot_id: str | None = None,
        pool_key: str | None = None,
    ) -> dict[str, Any]:
        """Record shared 429 pressure, lower concurrency, and open bucket + pool cooldown."""
        return self._record(
            bucket_key,
            observation,
            pressure=True,
            rpm_limit=rpm_limit,
            tpm_limit=tpm_limit,
            slot_id=slot_id,
            pool_key=pool_key,
        )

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
            self._ensure(bucket_key, rpm_limit, tpm_limit)
            now = self._clock()
            policy = self._policy
            if policy is not None:
                self._slots.note(bucket_key, slot_id, now + cooldown_seconds(stored, policy, now))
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
                updated = True
            if pool_key and self._pools.get(pool_key) is not None:
                self._pools.add_tokens(pool_key, tokens, now)
                updated = True
            if updated:
                self._persist()

    def status(self) -> dict[str, Any]:
        """Return a compact, public snapshot of active buckets, pools, and cooldowns."""
        now = self._clock()
        with self._cv:
            buckets = [
                self._public_bucket(key, bucket, now)
                for key, bucket in sorted(self._buckets.items())
            ]
            pools = self._pools.public_snapshot(now)
            slot_cooldowns = self._slots.snapshot(now)
        return {
            "active_buckets": len(buckets),
            "buckets": buckets,
            "active_pools": len(pools),
            "pools": pools,
            "slot_cooldowns": slot_cooldowns,
        }

    def _record(  # noqa: PLR0913
        self,
        bucket_key: str,
        observation: Mapping[str, Any],
        *,
        pressure: bool,
        rpm_limit: int | None,
        tpm_limit: int | None,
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
            bucket = self._ensure(bucket_key, rpm_limit, tpm_limit)
            self._apply_observation(bucket, stored, pressure=pressure)
            pool = self._ensure_pool(pool_key, rpm_limit, tpm_limit, slot_id)
            if pool is not None:
                self._pools.apply_observation(
                    pool, stored, self._policy, self._clock(), pressure=pressure
                )
            self._persist()
            self._cv.notify_all()
        publish_quota_observation(stored)
        return stored

    def _apply_observation(
        self, bucket: BucketState, observation: Mapping[str, Any], *, pressure: bool
    ) -> None:
        if self._policy is None:
            return
        apply_bucket_observation(
            bucket,
            observation,
            self._policy,
            self._clock(),
            pressure=pressure,
            cooldown_fn=cooldown_seconds,
            success_concurrency_fn=adapted_success_concurrency,
        )

    def _ensure_pool(
        self,
        pool_key: str | None,
        rpm_limit: int | None,
        tpm_limit: int | None,
        slot_id: str | None,
    ) -> PoolState | None:
        if not pool_key or self._policy is None:
            return None
        return self._pools.ensure(
            pool_key,
            min_concurrency=self._policy.min_concurrency,
            now=self._clock(),
            rpm_limit=rpm_limit,
            tpm_limit=tpm_limit,
            slot_id=slot_id,
        )

    def _ensure(self, bucket_key: str, rpm_limit: int | None, tpm_limit: int | None) -> BucketState:
        policy = self._policy
        if policy is None:
            return BucketState(concurrency=0)
        minimum = policy.min_concurrency
        bucket = self._buckets.get(bucket_key)
        if bucket is None:
            bucket = BucketState(concurrency=minimum, window_started=self._clock())
            self._buckets[bucket_key] = bucket
        if rpm_limit is not None:
            bucket.rpm_limit = rpm_limit
        if tpm_limit is not None:
            bucket.tpm_limit = tpm_limit
        return bucket

    def _reserve_or_delay(
        self,
        bucket: BucketState,
        pool: PoolState | None = None,
        extra_delay: float = 0.0,
    ) -> float | None:
        now = self._clock()
        pool_delay = self._pools.delay(pool, now) if pool is not None else 0.0
        delay = max(
            0.0,
            bucket.cooldown_until - now,
            bucket.header_reset_until - now,
            bucket_budget_delay(bucket, now),
            pool_delay,
            extra_delay,
        )
        if delay > 0:
            return delay
        if bucket.concurrency <= 0 or bucket.in_flight >= bucket.concurrency:
            return 0.0
        if pool is not None and not self._pools.can_reserve(pool):
            return 0.0
        bucket.in_flight += 1
        if pool is not None:
            pool.in_flight += 1
        return None

    def _public_bucket(self, key: str, bucket: BucketState, now: float) -> dict[str, Any]:
        cool = max(0.0, bucket.cooldown_until - now, bucket.header_reset_until - now)
        return {
            "bucket_key": key,
            "concurrency": bucket.concurrency,
            "in_flight": bucket.in_flight,
            "cooldown_seconds": round(cool, 3),
            "quota_source": bucket.quota_source,
            "rpm_limit": bucket.rpm_limit,
            "tpm_limit": bucket.tpm_limit,
            "success_count": bucket.success_count,
            "pressure_count": bucket.pressure_count,
        }

    def _persist(self) -> None:
        payload = {
            "version": 1,
            "buckets": {key: persisted_bucket(bucket) for key, bucket in self._buckets.items()},
            "pools": self._pools.export_state(),
            "slot_cooldowns": self._slots.export_state(),
        }
        atomic_write_quota_state(self._state_path, payload)

    def _load(self) -> None:
        if self._policy is None:
            return
        stored = load_quota_state(self._state_path)
        raw_buckets = stored.get("buckets")
        if isinstance(raw_buckets, Mapping):
            for key, raw in raw_buckets.items():
                if isinstance(raw, Mapping):
                    self._buckets[str(key)] = bucket_from_stored(raw, self._policy.min_concurrency)
        self._pools.load_state(stored.get("pools"), self._policy.min_concurrency)
        self._slots.load_state(stored.get("slot_cooldowns"))
