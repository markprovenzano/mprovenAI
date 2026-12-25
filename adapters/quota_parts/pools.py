"""Dynamic shared provider account and project pool coordination."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from adapters.quota_parts.buckets import safe_bucket_token
from adapters.quota_parts.headers import (
    adapted_success_concurrency,
    escalated_pressure_cooldown_seconds,
    header_reset_delay,
)
from adapters.quota_parts.policy import AimdPolicy

SECONDS_PER_MINUTE = 60.0


def _opt_str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _opt_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _stored_float(raw: Mapping[str, Any], key: str) -> float:
    value = raw.get(key, 0)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    return float(value)


def _stored_int(raw: Mapping[str, Any], key: str, default: int) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value


@dataclass
class PoolState:
    """Shared dynamic concurrency, headroom, and backoff state for one provider account pool."""

    concurrency: int
    in_flight: int = 0
    cooldown_until: float = 0.0
    header_reset_until: float = 0.0
    requests_used: int = 0
    tokens_used: int = 0
    window_started: float = 0.0
    quota_source: str = "catalog_fallback"
    effective_rpm_limit: int | None = None
    effective_tpm_limit: int | None = None
    observed_rpm_ceiling: int | None = None
    remaining_requests: int | None = None
    remaining_tokens: int | None = None
    member_slots: set[str] = field(default_factory=set)
    success_count: int = 0
    pressure_count: int = 0
    consecutive_pressure: int = 0
    quota_cap_scope: str | None = None
    concurrency_cap: int | None = None


class PoolCoordinator:
    """Manage dynamic shared account/project pools beside per-bucket pacing."""

    def __init__(self) -> None:
        self._pools: dict[str, PoolState] = {}
        self._caps: dict[str, int] = {}

    def get(self, pool_key: str | None) -> PoolState | None:
        """Return the active ``PoolState`` for ``pool_key`` when present."""
        return self._pools.get(pool_key) if pool_key else None

    def set_concurrency_cap(self, pool_key: str, max_concurrency: int) -> None:
        """Cap concurrency on ``pool_key`` (for example to 1 on shared constrained pools)."""
        clean = pool_key.strip()
        if not clean:
            return
        cap = max(1, int(max_concurrency))
        self._caps[clean] = min(self._caps[clean], cap) if clean in self._caps else cap
        if (pool := self._pools.get(clean)) is not None:
            pool.concurrency_cap = self._caps[clean]
            pool.concurrency = min(pool.concurrency, self._caps[clean])

    def ensure(  # noqa: PLR0913
        self,
        pool_key: str,
        *,
        min_concurrency: int,
        now: float,
        rpm_limit: int | None,
        tpm_limit: int | None,
        slot_id: str | None,
    ) -> PoolState:
        """Create or update a shared provider pool without losing tighter sibling ceilings."""
        pool = self._pools.get(pool_key)
        cap = self._caps.get(pool_key)
        if pool is None:
            init_c = min(min_concurrency, cap) if cap is not None else min_concurrency
            pool = PoolState(concurrency=max(1, init_c), window_started=now, concurrency_cap=cap)
            self._pools[pool_key] = pool
        elif cap is not None:
            pool.concurrency_cap = cap
            pool.concurrency = min(pool.concurrency, cap)
        if slot_id and slot_id.strip():
            pool.member_slots.add(safe_bucket_token(slot_id))
        if pool.quota_source != "provider_header":
            pool.effective_rpm_limit = _tighter_limit(pool.effective_rpm_limit, rpm_limit)
            pool.effective_tpm_limit = _tighter_limit(pool.effective_tpm_limit, tpm_limit)
        return pool

    def delay(self, pool: PoolState, now: float) -> float:
        """Return remaining cooldown, header-reset, or minute-window wait for ``pool``."""
        return max(
            0.0,
            pool.cooldown_until - now,
            pool.header_reset_until - now,
            self._budget_delay(pool, now),
        )

    def can_reserve(self, pool: PoolState) -> bool:
        """Return True when ``pool`` has an open concurrency permit."""
        return pool.concurrency > 0 and pool.in_flight < pool.concurrency

    def apply_observation(
        self,
        pool: PoolState,
        observation: Mapping[str, Any],
        policy: AimdPolicy,
        now: float,
        *,
        pressure: bool,
    ) -> None:
        """Update shared pool concurrency, headroom, and dynamic limits from live traffic."""
        self._roll_window(pool, now, pressure=pressure)
        pool.quota_source = str(observation.get("quota_source") or "catalog_fallback")
        lim_req = _opt_int(observation.get("limit_requests"))
        lim_tok = _opt_int(observation.get("limit_tokens"))
        if lim_req is not None and lim_req > 0:
            pool.effective_rpm_limit = lim_req
        if lim_tok is not None and lim_tok > 0:
            pool.effective_tpm_limit = lim_tok
        rem_req = _opt_int(observation.get("remaining_requests"))
        rem_tok = _opt_int(observation.get("remaining_tokens"))
        pool.remaining_requests = rem_req
        pool.remaining_tokens = rem_tok
        pool.requests_used += 1
        if pressure:
            decreased = math.floor(pool.concurrency * policy.multiplicative_decrease_factor)
            pool.concurrency = max(policy.min_concurrency, int(decreased))
            pool.pressure_count += 1
            pool.consecutive_pressure += 1
            cap_scope = _opt_str(observation.get("quota_cap_scope"))
            if cap_scope:
                pool.quota_cap_scope = cap_scope
            delay = escalated_pressure_cooldown_seconds(
                header_reset_delay(observation, policy, now),
                default_cooldown_seconds=policy.default_cooldown_seconds,
                consecutive_pressure=pool.consecutive_pressure,
                quota_cap_scope=cap_scope,
            )
            pool.cooldown_until = max(pool.cooldown_until, now + delay)
            if pool.quota_source != "provider_header" and pool.requests_used > 0:
                prior = pool.observed_rpm_ceiling
                learned = max(1, pool.requests_used)
                pool.observed_rpm_ceiling = learned if prior is None else min(prior, learned)
            return
        pool.success_count += 1
        pool.consecutive_pressure = 0
        pool.quota_cap_scope = None
        if rem_req == 0 or rem_tok == 0:
            pool.header_reset_until = max(
                pool.header_reset_until, now + header_reset_delay(observation, policy, now)
            )
            pool.concurrency = policy.min_concurrency
            return
        if now >= pool.cooldown_until and now >= pool.header_reset_until:
            grown = adapted_success_concurrency(pool.concurrency, policy, rem_req, rem_tok)
            pool.concurrency = (
                min(grown, pool.concurrency_cap) if pool.concurrency_cap is not None else grown
            )

    def add_tokens(self, pool_key: str, tokens: int, now: float) -> None:
        """Account completion tokens against the shared pool's active minute window."""
        pool = self._pools.get(pool_key)
        if pool is None or tokens <= 0:
            return
        self._roll_window(pool, now, pressure=False)
        pool.tokens_used += tokens

    @staticmethod
    def _common_fields(pool: PoolState) -> dict[str, Any]:
        return {
            "concurrency": pool.concurrency,
            "quota_source": pool.quota_source,
            "effective_rpm_limit": pool.effective_rpm_limit,
            "effective_tpm_limit": pool.effective_tpm_limit,
            "observed_rpm_ceiling": pool.observed_rpm_ceiling,
            "remaining_requests": pool.remaining_requests,
            "remaining_tokens": pool.remaining_tokens,
            "member_slots": sorted(pool.member_slots),
            "success_count": pool.success_count,
            "pressure_count": pool.pressure_count,
            "consecutive_pressure": pool.consecutive_pressure,
            "quota_cap_scope": pool.quota_cap_scope,
        }

    def public_snapshot(self, now: float) -> list[dict[str, Any]]:
        """Return redacted pool snapshots sorted by pool key."""
        return [
            {
                "pool_key": key,
                **self._common_fields(pool),
                "in_flight": pool.in_flight,
                "cooldown_seconds": round(
                    max(0.0, pool.cooldown_until - now, pool.header_reset_until - now), 3
                ),
                "concurrency_cap": pool.concurrency_cap,
            }
            for key, pool in sorted(self._pools.items())
        ]

    def export_state(self) -> dict[str, dict[str, Any]]:
        """Serialize durable shared pool fields for atomic ledger persistence."""
        return {
            key: {
                **self._common_fields(pool),
                "cooldown_until": pool.cooldown_until,
                "header_reset_until": pool.header_reset_until,
                "requests_used": pool.requests_used,
                "tokens_used": pool.tokens_used,
                "window_started": pool.window_started,
            }
            for key, pool in self._pools.items()
        }

    def load_state(self, raw: object, min_concurrency: int) -> None:
        """Restore shared pool state from a persisted quota-state document."""
        self._pools.clear()
        if not isinstance(raw, Mapping):
            return
        for key, value in raw.items():
            if not isinstance(value, Mapping):
                continue
            source = str(value.get("quota_source") or "catalog_fallback")
            if source not in {"provider_header", "catalog_fallback"}:
                source = "catalog_fallback"
            raw_slots = value.get("member_slots")
            slots = (
                {safe_bucket_token(str(s)) for s in raw_slots if str(s).strip()}
                if isinstance(raw_slots, Sequence) and not isinstance(raw_slots, str | bytes)
                else set()
            )
            cap = self._caps.get(str(key))
            stored_c = max(min_concurrency, _stored_int(value, "concurrency", min_concurrency))
            self._pools[str(key)] = PoolState(
                concurrency=min(stored_c, cap) if cap is not None else stored_c,
                cooldown_until=_stored_float(value, "cooldown_until"),
                header_reset_until=_stored_float(value, "header_reset_until"),
                requests_used=max(0, _stored_int(value, "requests_used", 0)),
                tokens_used=max(0, _stored_int(value, "tokens_used", 0)),
                window_started=_stored_float(value, "window_started"),
                quota_source=source,
                effective_rpm_limit=_opt_int(value.get("effective_rpm_limit")),
                effective_tpm_limit=_opt_int(value.get("effective_tpm_limit")),
                observed_rpm_ceiling=_opt_int(value.get("observed_rpm_ceiling")),
                remaining_requests=_opt_int(value.get("remaining_requests")),
                remaining_tokens=_opt_int(value.get("remaining_tokens")),
                member_slots=slots,
                success_count=max(0, _stored_int(value, "success_count", 0)),
                pressure_count=max(0, _stored_int(value, "pressure_count", 0)),
                consecutive_pressure=max(0, _stored_int(value, "consecutive_pressure", 0)),
                quota_cap_scope=_opt_str(value.get("quota_cap_scope")),
                concurrency_cap=cap,
            )

    def _budget_delay(self, pool: PoolState, now: float) -> float:
        if pool.window_started > 0 and now - pool.window_started >= SECONDS_PER_MINUTE:
            return 0.0
        delays: list[float] = []
        rpm_cap = _active_rpm_cap(pool)
        if pool.quota_source != "provider_header" and rpm_cap and pool.requests_used >= rpm_cap:
            delays.append(pool.window_started + SECONDS_PER_MINUTE - now)
        if (
            pool.quota_source != "provider_header"
            and pool.effective_tpm_limit
            and pool.tokens_used >= pool.effective_tpm_limit
        ):
            delays.append(pool.window_started + SECONDS_PER_MINUTE - now)
        return max(delays) if delays else 0.0

    def _roll_window(self, pool: PoolState, now: float, *, pressure: bool) -> None:
        if pool.window_started <= 0 or now - pool.window_started >= SECONDS_PER_MINUTE:
            if (
                not pressure
                and pool.observed_rpm_ceiling is not None
                and pool.requests_used > 0
                and now >= pool.cooldown_until
            ):
                pool.observed_rpm_ceiling += 1
                if (
                    pool.effective_rpm_limit is not None
                    and pool.observed_rpm_ceiling >= pool.effective_rpm_limit
                ):
                    pool.observed_rpm_ceiling = None
            pool.window_started = now
            pool.requests_used = 0
            pool.tokens_used = 0


def _tighter_limit(existing: int | None, incoming: int | None) -> int | None:
    valid_in = incoming if isinstance(incoming, int) and incoming > 0 else None
    if valid_in is None:
        return existing
    if existing is None or existing <= 0:
        return valid_in
    return min(existing, valid_in)


def _active_rpm_cap(pool: PoolState) -> int | None:
    candidates = [
        val for val in (pool.effective_rpm_limit, pool.observed_rpm_ceiling) if val and val > 0
    ]
    return min(candidates) if candidates else None


__all__ = [
    "PoolCoordinator",
    "PoolState",
    "adapted_success_concurrency",
    "header_reset_delay",
]
