"""Dynamic quota bucket keys derived from provider, endpoint host, and secret ref."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from adapters.quota_parts.headers import escalated_pressure_cooldown_seconds
from adapters.quota_parts.policy import AimdPolicy
from adapters.quota_parts.trickle import compute_trickle_interval_seconds
from mprovenAI.harness.runtime_policy import redact_sensitive_text

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_SECONDS_PER_MINUTE = 60.0


@dataclass
class BucketState:
    """In-process pacing state for one provider and credential bucket."""

    concurrency: int
    in_flight: int = 0
    cooldown_until: float = 0.0
    header_reset_until: float = 0.0
    requests_used: int = 0
    tokens_used: int = 0
    window_started: float = 0.0
    quota_source: str = "catalog_fallback"
    rpm_limit: int | None = None
    tpm_limit: int | None = None
    daily_request_limit: int | None = None
    min_interval_seconds: float = 0.0
    next_permit_at: float = 0.0
    limit_requests: int | None = None
    limit_tokens: int | None = None
    remaining_requests: int | None = None
    remaining_tokens: int | None = None
    success_count: int = 0
    pressure_count: int = 0
    consecutive_pressure: int = 0
    quota_cap_scope: str | None = None


def endpoint_host(endpoint_url: str | None) -> str:
    """Return the lowercase hostname of ``endpoint_url`` or a neutral placeholder."""
    host = (urlparse(endpoint_url or "").hostname or "").strip().lower()
    return host or "unspecified-host"


def is_loopback_endpoint(endpoint_url: str | None) -> bool:
    """Return True when ``endpoint_url`` targets a loopback inference runtime."""
    return endpoint_host(endpoint_url) in _LOOPBACK_HOSTS


def _fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def safe_bucket_token(raw: str) -> str:
    """Return ``raw`` when it is free of secrets and PII, otherwise a stable hash."""
    cleaned = raw.strip()
    if not cleaned:
        return "unspecified"
    redacted = redact_sensitive_text(cleaned, redact_pii=True)
    if redacted != cleaned:
        return f"redacted-{_fingerprint(cleaned)}"
    return cleaned


def derive_bucket_key(
    *,
    provider: str,
    endpoint_url: str | None,
    secret_ref: str | None,
    quota_bucket_key: str | None,
) -> str:
    """Derive a public bucket key, honoring an explicit catalog key when present."""
    explicit = (quota_bucket_key or "").strip()
    if explicit:
        return safe_bucket_token(explicit)
    provider_token = safe_bucket_token(provider.strip() or "unspecified")
    host = endpoint_host(endpoint_url)
    cleaned_secret = secret_ref.strip() if secret_ref and secret_ref.strip() else ""
    secret_token = _fingerprint(cleaned_secret) if cleaned_secret else "open"
    return safe_bucket_token(f"{provider_token}|{host}|{secret_token}")


def derive_pool_key(
    *,
    provider: str,
    endpoint_url: str | None,
    secret_ref: str | None,
    quota_pool_key: str | None,
) -> str:
    """Derive a public shared provider pool key from catalog metadata or account identity."""
    explicit = (quota_pool_key or "").strip()
    if explicit:
        return safe_bucket_token(explicit)
    provider_token = safe_bucket_token(provider.strip() or "unspecified")
    host = endpoint_host(endpoint_url)
    cleaned_secret = secret_ref.strip() if secret_ref and secret_ref.strip() else ""
    secret_token = _fingerprint(cleaned_secret) if cleaned_secret else "open"
    return safe_bucket_token(f"pool|{provider_token}|{host}|{secret_token}")


def _opt_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def roll_bucket_window(bucket: BucketState, now: float) -> None:
    """Reset per-minute counters on ``bucket`` once 60 seconds have elapsed."""
    if bucket.window_started <= 0 or now - bucket.window_started >= _SECONDS_PER_MINUTE:
        bucket.window_started = now
        bucket.requests_used = 0
        bucket.tokens_used = 0


def bucket_budget_delay(bucket: BucketState, now: float) -> float:
    """Return catalog-fallback minute-window or trickle spacing wait seconds for ``bucket``."""
    delays: list[float] = []
    if bucket.min_interval_seconds > 0.0 and bucket.next_permit_at > now:
        delays.append(bucket.next_permit_at - now)
    if bucket.quota_source != "provider_header" and not (
        bucket.window_started > 0 and now - bucket.window_started >= _SECONDS_PER_MINUTE
    ):
        if bucket.rpm_limit and bucket.requests_used >= bucket.rpm_limit:
            delays.append(bucket.window_started + _SECONDS_PER_MINUTE - now)
        if bucket.tpm_limit and bucket.tokens_used >= bucket.tpm_limit:
            delays.append(bucket.window_started + _SECONDS_PER_MINUTE - now)
    return max(delays) if delays else 0.0


def apply_bucket_observation(  # noqa: PLR0913
    bucket: BucketState,
    observation: Mapping[str, Any],
    policy: AimdPolicy,
    now: float,
    *,
    pressure: bool,
    cooldown_fn: Any,
    success_concurrency_fn: Any,
) -> None:
    """Apply one live or fallback quota observation onto ``bucket``."""
    roll_bucket_window(bucket, now)
    bucket.quota_source = str(observation.get("quota_source") or "catalog_fallback")
    if (lim_req := _opt_int(observation.get("limit_requests"))) is not None and lim_req > 0:
        bucket.limit_requests = lim_req
    if (lim_tok := _opt_int(observation.get("limit_tokens"))) is not None and lim_tok > 0:
        bucket.limit_tokens = lim_tok
    bucket.remaining_requests = _opt_int(observation.get("remaining_requests"))
    bucket.remaining_tokens = _opt_int(observation.get("remaining_tokens"))
    bucket.min_interval_seconds = compute_trickle_interval_seconds(
        policy,
        rpm_limit=bucket.rpm_limit,
        daily_request_limit=bucket.daily_request_limit,
        observation=observation,
        now=now,
    )
    if bucket.quota_source != "provider_header":
        bucket.requests_used += 1
    if pressure:
        decreased = math.floor(bucket.concurrency * policy.multiplicative_decrease_factor)
        bucket.concurrency = max(policy.min_concurrency, int(decreased))
        bucket.pressure_count += 1
        bucket.consecutive_pressure += 1
        raw_scope = observation.get("quota_cap_scope")
        cap_scope = raw_scope.strip() if isinstance(raw_scope, str) and raw_scope.strip() else None
        if cap_scope:
            bucket.quota_cap_scope = cap_scope
        delay = escalated_pressure_cooldown_seconds(
            cooldown_fn(observation, policy, now),
            default_cooldown_seconds=policy.default_cooldown_seconds,
            consecutive_pressure=bucket.consecutive_pressure,
            quota_cap_scope=cap_scope,
            policy=policy,
        )
        bucket.cooldown_until = max(bucket.cooldown_until, now + delay)
        return
    bucket.success_count += 1
    bucket.consecutive_pressure = 0
    bucket.quota_cap_scope = None
    if bucket.remaining_requests == 0 or bucket.remaining_tokens == 0:
        bucket.header_reset_until = max(
            bucket.header_reset_until, now + cooldown_fn(observation, policy, now)
        )
        bucket.concurrency = policy.min_concurrency
        return
    if now >= bucket.cooldown_until and now >= bucket.header_reset_until:
        bucket.concurrency = success_concurrency_fn(
            bucket.concurrency, policy, bucket.remaining_requests, bucket.remaining_tokens
        )
