"""Thread-safe AIMD quota and concurrency governor keyed by dynamic buckets."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from adapters.quota_parts.buckets import BucketState
from adapters.quota_parts.hooks import publish_quota_observation
from adapters.quota_parts.policy import AimdPolicy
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
    retry_after = observation.get("retry_after_seconds")
    if isinstance(retry_after, int) and not isinstance(retry_after, bool) and retry_after >= 0:
        return float(retry_after)
    reset_value = observation.get("reset_value")
    if isinstance(reset_value, int) and not isinstance(reset_value, bool) and reset_value >= 0:
        if reset_value >= _UNIX_TIMESTAMP_FLOOR:
            return max(0.0, float(reset_value) - now)
        return float(reset_value)
    return float(policy.default_cooldown_seconds)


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
        self._slots = SlotFaultBook()
        self._load()

    @property
    def policy(self) -> AimdPolicy | None:
        """Return the catalog AIMD policy, or None when pacing is inactive."""
        return self._policy

    def acquire(
        self,
        bucket_key: str,
        *,
        rpm_limit: int | None,
        tpm_limit: int | None,
        slot_id: str | None = None,
    ) -> None:
        """Block until ``bucket_key`` has a permit and this slot's cooldown is open."""
        if self._policy is None:
            return
        with self._cv:
            bucket = self._ensure(bucket_key, rpm_limit, tpm_limit)
        while True:
            with self._cv:
                extra = self._slots.delay(bucket_key, slot_id, self._clock())
                delay = self._reserve_or_delay(bucket, extra)
                if delay is None:
                    return
            if delay > 0:
                self._sleeper(delay)
            else:
                with self._cv:
                    self._cv.wait(timeout=_PERMIT_POLL_SECONDS)

    def release(self, bucket_key: str) -> None:
        """Return one in-flight permit for ``bucket_key``."""
        with self._cv:
            bucket = self._buckets.get(bucket_key)
            if bucket is None:
                return
            bucket.in_flight = max(0, bucket.in_flight - 1)
            self._cv.notify_all()

    def record_success(
        self,
        bucket_key: str,
        observation: Mapping[str, Any],
        *,
        rpm_limit: int | None,
        tpm_limit: int | None,
    ) -> dict[str, Any]:
        """Record a clean response and additively raise bucket concurrency."""
        return self._record(
            bucket_key, observation, pressure=False, rpm_limit=rpm_limit, tpm_limit=tpm_limit
        )

    def record_pressure(
        self,
        bucket_key: str,
        observation: Mapping[str, Any],
        *,
        rpm_limit: int | None,
        tpm_limit: int | None,
    ) -> dict[str, Any]:
        """Record shared 429 pressure, lower concurrency, and open a bucket cooldown."""
        return self._record(
            bucket_key, observation, pressure=True, rpm_limit=rpm_limit, tpm_limit=tpm_limit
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

    def add_tokens(self, bucket_key: str, tokens: int) -> None:
        """Account catalog-fallback tokens against the active minute window."""
        if tokens <= 0 or self._policy is None:
            return
        with self._cv:
            bucket = self._buckets.get(bucket_key)
            if bucket is None or bucket.quota_source == "provider_header":
                return
            self._roll_window(bucket, self._clock())
            bucket.tokens_used += tokens
            self._persist()

    def status(self) -> dict[str, Any]:
        """Return a compact, public snapshot of active buckets and cooldowns."""
        now = self._clock()
        with self._cv:
            buckets = [
                self._public_bucket(key, bucket, now)
                for key, bucket in sorted(self._buckets.items())
            ]
            slot_cooldowns = self._slots.snapshot(now)
        return {
            "active_buckets": len(buckets),
            "buckets": buckets,
            "slot_cooldowns": slot_cooldowns,
        }

    def _record(
        self,
        bucket_key: str,
        observation: Mapping[str, Any],
        *,
        pressure: bool,
        rpm_limit: int | None,
        tpm_limit: int | None,
    ) -> dict[str, Any]:
        stored = dict(observation)
        stored["pressure"] = pressure
        if self._policy is None:
            publish_quota_observation(stored)
            return stored
        with self._cv:
            bucket = self._ensure(bucket_key, rpm_limit, tpm_limit)
            self._apply_observation(bucket, stored, pressure=pressure)
            self._persist()
            self._cv.notify_all()
        publish_quota_observation(stored)
        return stored

    def _apply_observation(
        self, bucket: BucketState, observation: Mapping[str, Any], *, pressure: bool
    ) -> None:
        policy = self._policy
        if policy is None:
            return
        now = self._clock()
        self._roll_window(bucket, now)
        bucket.quota_source = str(observation.get("quota_source") or "catalog_fallback")
        bucket.remaining_requests = _optional_int(observation.get("remaining_requests"))
        bucket.remaining_tokens = _optional_int(observation.get("remaining_tokens"))
        if bucket.quota_source != "provider_header":
            bucket.requests_used += 1
        if pressure:
            decreased = math.floor(bucket.concurrency * policy.multiplicative_decrease_factor)
            bucket.concurrency = max(policy.min_concurrency, int(decreased))
            bucket.cooldown_until = now + cooldown_seconds(observation, policy, now)
            bucket.pressure_count += 1
            return
        bucket.success_count += 1
        if now >= bucket.cooldown_until:
            bucket.concurrency = min(
                policy.max_concurrency,
                bucket.concurrency + policy.additive_increase_step,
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

    def _reserve_or_delay(self, bucket: BucketState, extra_delay: float = 0.0) -> float | None:
        now = self._clock()
        delay = max(0.0, bucket.cooldown_until - now, self._budget_delay(bucket, now), extra_delay)
        if delay > 0:
            return delay
        if bucket.concurrency <= 0 or bucket.in_flight >= bucket.concurrency:
            return 0.0
        bucket.in_flight += 1
        return None

    def _budget_delay(self, bucket: BucketState, now: float) -> float:
        if bucket.quota_source == "provider_header":
            return 0.0
        if bucket.window_started > 0 and now - bucket.window_started >= SECONDS_PER_MINUTE:
            return 0.0
        delays: list[float] = []
        if bucket.rpm_limit and bucket.requests_used >= bucket.rpm_limit:
            delays.append(bucket.window_started + SECONDS_PER_MINUTE - now)
        if bucket.tpm_limit and bucket.tokens_used >= bucket.tpm_limit:
            delays.append(bucket.window_started + SECONDS_PER_MINUTE - now)
        return max(delays) if delays else 0.0

    def _roll_window(self, bucket: BucketState, now: float) -> None:
        if bucket.window_started <= 0 or now - bucket.window_started >= SECONDS_PER_MINUTE:
            bucket.window_started = now
            bucket.requests_used = 0
            bucket.tokens_used = 0

    def _public_bucket(self, key: str, bucket: BucketState, now: float) -> dict[str, Any]:
        return {
            "bucket_key": key,
            "concurrency": bucket.concurrency,
            "in_flight": bucket.in_flight,
            "cooldown_seconds": round(max(0.0, bucket.cooldown_until - now), 3),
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
            "slot_cooldowns": self._slots.export_state(),
        }
        atomic_write_quota_state(self._state_path, payload)

    def _load(self) -> None:
        if self._policy is None:
            return
        stored = load_quota_state(self._state_path)
        raw_buckets = stored.get("buckets")
        if not isinstance(raw_buckets, Mapping):
            return
        for key, raw in raw_buckets.items():
            if isinstance(raw, Mapping):
                self._buckets[str(key)] = bucket_from_stored(raw, self._policy.min_concurrency)
        self._slots.load_state(stored.get("slot_cooldowns"))


def _optional_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value
