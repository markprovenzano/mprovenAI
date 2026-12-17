"""Dynamic quota bucket keys derived from provider, endpoint host, and secret ref."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from urllib.parse import urlparse

from mprovenAI.harness.runtime_policy import redact_sensitive_text

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


@dataclass
class BucketState:
    """In-process pacing state for one provider and credential bucket."""

    concurrency: int
    in_flight: int = 0
    cooldown_until: float = 0.0
    requests_used: int = 0
    tokens_used: int = 0
    window_started: float = 0.0
    quota_source: str = "catalog_fallback"
    rpm_limit: int | None = None
    tpm_limit: int | None = None
    remaining_requests: int | None = None
    remaining_tokens: int | None = None
    success_count: int = 0
    pressure_count: int = 0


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
