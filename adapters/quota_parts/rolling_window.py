"""Rolling per-slot latency/timeout window, telemetry seeding, and dynamic timeout backoff."""

from __future__ import annotations

import math
import statistics
import threading
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from adapters.quota_parts.admission_policy import AdmissionPolicy, load_admission_policy
from adapters.quota_parts.admission_state import (
    base_slot_of,
    build_slot_inspection,
    compute_dynamic_timeout_backoff_seconds,
    decay_pair_stale_cooldowns,
    empty_admission_state,
    ensure_governor_pair,
    inspect_and_decay_admission,
    iter_telemetry_seed_entries,
    normalize_telemetry_key,
    positive_ms,
)

_MS_PER_SECOND = 1000.0
_COLD_START_MIN_LIVE_SAMPLES = 3


@dataclass(frozen=True)
class OutcomeSample:
    """One compact rolling outcome observation for adaptive timeout and concurrency pacing."""

    latency_ms: int
    timed_out: bool
    failed: bool
    status_code: int | None
    timestamp: float


class RollingOutcomeWindow:
    """Thread-safe per-slot rolling latency, timeout-streak, and telemetry-seeded tracker."""

    def __init__(self, *, window_size: int = 20) -> None:
        self._window_size = max(1, int(window_size))
        self._lock = threading.Lock()
        self._samples: dict[str, deque[OutcomeSample]] = {}
        self._seeded: dict[str, tuple[float, float]] = {}
        self._timeout_streaks: dict[str, int] = {}

    def seed_slot_baseline(
        self,
        slot_id: str,
        latency_ms: float | int,
        *,
        p95_latency_ms: float | int | None = None,
    ) -> bool:
        """Seed read-only historical latency priors for ``slot_id`` ahead of live calls."""
        key = normalize_telemetry_key(slot_id)
        p50 = positive_ms(latency_ms)
        if not key or p50 is None:
            return False
        p95_raw = positive_ms(p95_latency_ms)
        p95 = max(p50, p95_raw) if p95_raw is not None else p50
        with self._lock:
            prev = self._seeded.get(key)
            self._seeded[key] = (
                (p50, p95) if prev is None else (max(prev[0], p50), max(prev[1], p95))
            )
        return True

    def seed_from_telemetry(
        self,
        *,
        warehouse_signals: Mapping[str, Any] | None = None,
        routing_feedback: Mapping[str, Any] | None = None,
        observed_latencies: Mapping[Any, float] | None = None,
    ) -> int:
        """Seed baseline latencies from read-only warehouse and routing-feedback snapshots."""
        sources: list[Any] = [observed_latencies]
        if isinstance(routing_feedback, Mapping):
            sources.extend((routing_feedback.get("slot_outcomes"), routing_feedback.get("by_slot")))
        sources.append(warehouse_signals)
        seeded = 0
        for src in sources:
            for key, p50, p95 in iter_telemetry_seed_entries(src):
                seeded += int(self.seed_slot_baseline(key, p50, p95_latency_ms=p95))
        return seeded

    def seeded_baseline_ms(self, slot_id: str) -> float | None:
        """Return seeded P50 latency baseline in milliseconds for ``slot_id``, or None."""
        pair = self._lookup_seeded(slot_id)
        return pair[0] if pair is not None else None

    def record(  # noqa: PLR0913
        self,
        slot_id: str,
        *,
        latency_ms: int,
        timed_out: bool,
        failed: bool,
        status_code: int | None = None,
        timestamp: float = 0.0,
        fault_key: str | None = None,
    ) -> None:
        """Append one executed outcome sample and update consecutive timeout streak."""
        clean = slot_id.strip()
        if not clean:
            return
        fkey = normalize_telemetry_key(fault_key) if fault_key and fault_key.strip() else clean
        sample = OutcomeSample(
            latency_ms=max(0, int(latency_ms)),
            timed_out=bool(timed_out),
            failed=bool(failed),
            status_code=status_code if isinstance(status_code, int) else None,
            timestamp=float(timestamp),
        )
        with self._lock:
            for target in (clean,) if fkey == clean else (clean, fkey):
                buf = self._samples.get(target)
                if buf is None:
                    buf = deque(maxlen=self._window_size)
                    self._samples[target] = buf
                buf.append(sample)
            self._timeout_streaks[fkey] = (
                self._timeout_streaks.get(fkey, 0) + 1 if sample.timed_out else 0
            )

    def timeout_streak(self, slot_id: str) -> int:
        """Return current consecutive timeout streak for ``slot_id`` or fault key."""
        clean = normalize_telemetry_key(slot_id)
        with self._lock:
            return int(self._timeout_streaks.get(clean, 0))

    def sample_count(self, slot_id: str) -> int:
        """Return number of live rolling samples recorded for ``slot_id``."""
        with self._lock:
            buf = self._samples.get(normalize_telemetry_key(slot_id))
            return len(buf) if buf is not None else 0

    def _lookup_samples(self, key: str) -> list[OutcomeSample]:
        clean = normalize_telemetry_key(key)
        with self._lock:
            buf = self._samples.get(clean)
            if buf:
                return list(buf)
            base = base_slot_of(clean)
            base_buf = self._samples.get(base) if base != clean else None
            return list(base_buf) if base_buf else []

    def _lookup_seeded(self, key: str) -> tuple[float, float] | None:
        clean = normalize_telemetry_key(key)
        with self._lock:
            return self._seeded.get(clean) or self._seeded.get(base_slot_of(clean))

    def p50_latency_ms(self, slot_id: str) -> float | None:
        """Return observed median positive latency (preferring live non-timeout and seeded P50)."""
        samples = self._lookup_samples(slot_id)
        non_to = [s.latency_ms for s in samples if s.latency_ms > 0 and not s.timed_out]
        if non_to:
            return float(statistics.median(non_to))
        if (seeded := self._lookup_seeded(slot_id)) is not None:
            return float(seeded[0])
        all_pos = [s.latency_ms for s in samples if s.latency_ms > 0]
        return float(statistics.median(all_pos)) if all_pos else None

    def p95_latency_ms(self, slot_id: str) -> float | None:
        """Return rolling 95th-percentile positive latency merged with seeded cold-start priors."""
        samples = self._lookup_samples(slot_id)
        lats = sorted(s.latency_ms for s in samples if s.latency_ms > 0)
        seeded = self._lookup_seeded(slot_id)
        if not lats:
            return float(seeded[1]) if seeded is not None else None
        idx = min(len(lats) - 1, max(0, math.ceil(0.95 * len(lats)) - 1))
        live_p95 = float(lats[idx])
        if seeded is not None and len(lats) < _COLD_START_MIN_LIVE_SAMPLES:
            return max(live_p95, float(seeded[1]))
        return live_p95

    def timeout_rate(self, slot_id: str) -> float:
        """Return fraction of rolling samples that timed out for ``slot_id``."""
        samples = self._lookup_samples(slot_id)
        if not samples:
            return 0.0
        return round(sum(1 for s in samples if s.timed_out) / float(len(samples)), 4)

    def adaptive_timeout_seconds(  # noqa: PLR0913
        self,
        slot_id: str,
        *,
        base_timeout: float | None,
        is_cold_load: bool = False,
        cold_load_timeout: float | None = None,
        fault_key: str | None = None,
        policy: AdmissionPolicy | None = None,
    ) -> float | None:
        """Compute dynamic per-slot timeout from seeded/rolling P95, streak, and timeout rate."""
        pol = policy or load_admission_policy()
        key = normalize_telemetry_key(fault_key) if fault_key and fault_key.strip() else slot_id
        p95, t_rate, streak = (
            self.p95_latency_ms(key),
            self.timeout_rate(key),
            self.timeout_streak(key),
        )
        derived: float | None = None
        if p95 is not None:
            headroom = (p95 / _MS_PER_SECOND) * pol.p95_timeout_headroom_multiplier
            if streak >= 1 or t_rate >= pol.timeout_rate_degrade_threshold:
                headroom *= pol.p95_timeout_headroom_multiplier
            derived = max(
                pol.min_adaptive_timeout_seconds,
                min(pol.max_adaptive_timeout_seconds, round(headroom, 3)),
            )
        elif streak >= 1 and base_timeout is not None and base_timeout > 0:
            headroom = float(base_timeout) * pol.p95_timeout_headroom_multiplier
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
        self,
        slot_id: str,
        *,
        base_concurrency: int,
        fault_key: str | None = None,
        policy: AdmissionPolicy | None = None,
    ) -> int:
        """Apply AIMD concurrency reduction on timeout streak or elevated rolling timeout rate."""
        pol = policy or load_admission_policy()
        base = max(1, int(base_concurrency))
        key = normalize_telemetry_key(fault_key) if fault_key and fault_key.strip() else slot_id
        streak = self.timeout_streak(key)
        if streak >= max(2, pol.timeout_backoff_min_streak):
            return 1
        if streak >= 1 or self.timeout_rate(key) >= pol.timeout_rate_degrade_threshold:
            return max(1, math.floor(base * 0.5))
        return base

    def timeout_backoff_seconds(
        self,
        fault_key: str,
        *,
        slot_id: str | None = None,
        concurrency_reduced: bool = False,
        policy: AdmissionPolicy | None = None,
    ) -> float:
        """Compute dynamic latency-scaled timeout backoff for ``fault_key``."""
        key = normalize_telemetry_key(fault_key)
        p50 = self.p50_latency_ms(key)
        if p50 is None and slot_id:
            p50 = self.p50_latency_ms(slot_id)
        return compute_dynamic_timeout_backoff_seconds(
            timeout_streak=self.timeout_streak(key),
            observed_p50_ms=p50,
            timeout_rate=self.timeout_rate(key),
            concurrency_reduced=concurrency_reduced,
            policy=policy,
        )

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """Return compact rolling P50/P95, timeout-rate, and streak telemetry per slot."""
        with self._lock:
            keys = sorted({*self._samples, *self._seeded, *self._timeout_streaks})
        return {
            sid: {
                "samples": self.sample_count(sid),
                "p50_latency_ms": self.p50_latency_ms(sid),
                "p95_latency_ms": self.p95_latency_ms(sid),
                "timeout_rate": self.timeout_rate(sid),
                "timeout_streak": self.timeout_streak(sid),
            }
            for sid in keys
        }


__all__ = [
    "OutcomeSample",
    "RollingOutcomeWindow",
    "build_slot_inspection",
    "compute_dynamic_timeout_backoff_seconds",
    "decay_pair_stale_cooldowns",
    "empty_admission_state",
    "ensure_governor_pair",
    "inspect_and_decay_admission",
]
