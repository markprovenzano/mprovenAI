"""Pure regex, header-reset, and per-request payload-limit helpers for the quota classifier."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime, timedelta

from adapters.quota_engine.catalog import QuotaWindowSpec
from adapters.quota_engine.clock_resets import parse_provider_reset_header

HTTP_PAYMENT_REQUIRED = 402
SHORT_HEADER_CEILING_SECONDS = 3600  # safety-invariant: short vs daily reset boundary
PAYLOAD_COOLDOWN_SECONDS = 60  # safety-invariant: bounded per-request token ceiling backoff
PAYLOAD_RETRY_AFTER_MAX_SECONDS = 120  # safety-invariant: max Retry-After on payload ceiling
MIN_BURST_COOLDOWN_SECONDS = 60  # safety-invariant: minimum transient burst backoff
MAX_BURST_COOLDOWN_SECONDS = 300  # safety-invariant: maximum transient burst backoff

TIER_UNAVAILABLE_RE = re.compile(
    r"payment required|insufficient credits|insufficient balance|billing|credit balance|"
    r"free tier is not available|not available on the free tier|quota limit is 0|"
    r'limit: 0|"limit":\s*0|limit=0',
    re.IGNORECASE,
)
LONG_WINDOW_RE = re.compile(
    r"4006|daily neuron|neurons per day|per day|daily limit|daily quota|daily cap|"
    r"requests per day|tokens per day|monthly limit|monthly quota|trial limit|"
    r"trial calls|resets tomorrow|exceeded your current quota|\b(?:rpd|tpd)\b",
    re.IGNORECASE,
)
SHORT_WINDOW_RE = re.compile(
    r"per minute|requests per minute|tokens per minute|output tokens per minute|"
    r"token rate limit|rate limit reached|\b(?:rpm|tpm|otpm)\b",
    re.IGNORECASE,
)
PAYLOAD_LIMIT_RE = re.compile(
    r"request too large|expected output tokens exceed|output tokens per minute|"
    r"\botpm\b|\blimit\s+[0-9][0-9,]*\s*,\s*requested\s+[0-9][0-9,]*",
    re.IGNORECASE,
)
LEARNED_LIMIT_RE = re.compile(r"\blimit\s*[:=]?\s*([1-9][0-9,]*)", re.IGNORECASE)


def lower_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    """Return a stripped lowercase key/value view of non-empty HTTP response headers."""
    if not isinstance(headers, Mapping):
        return {}
    return {str(k).strip().lower(): str(v).strip() for k, v in headers.items() if str(v).strip()}


def header_remaining_requests(lower: Mapping[str, str]) -> int | None:
    """Parse ``x-ratelimit-remaining-requests`` as a non-negative integer when present."""
    raw = lower.get("x-ratelimit-remaining-requests")
    return int(raw) if raw and raw.isdigit() else None


def is_rpd_window(window_name: str) -> bool:
    """Return True when ``window_name`` designates a daily request-per-day window."""
    low = window_name.strip().lower()
    return low in {"rpd", "free_rpd"} or low.endswith("_rpd")


def extract_header_reset(headers: Mapping[str, str] | None, now: datetime) -> datetime | None:
    """Extract authoritative block reset timestamp without using open remaining-window clocks."""
    lower = lower_headers(headers)
    if (ra := lower.get("retry-after")) and (dt := parse_provider_reset_header(ra, now=now)):
        return dt
    pairs = (
        ("x-ratelimit-reset-requests", "x-ratelimit-remaining-requests"),
        ("x-ratelimit-reset-tokens", "x-ratelimit-remaining-tokens"),
    )
    for reset_key, rem_key in pairs:
        rem = lower.get(rem_key)
        if rem is not None and rem != "0":
            continue
        if (raw := lower.get(reset_key)) and (dt := parse_provider_reset_header(raw, now=now)):
            return dt
    return None


def extract_body_limit(text: str) -> int | None:
    """Extract positive integer ``Limit <N>`` ceiling from a 429 payload-size error body."""
    if (match := LEARNED_LIMIT_RE.search(text)) is None:
        return None
    digits = match.group(1).replace(",", "")
    return int(digits) if digits.isdigit() else None


def payload_target_reset(
    retry_after_dt: datetime | None,
    header_reset: datetime | None,
    spec: QuotaWindowSpec | None,
    current: datetime,
) -> datetime:
    """Compute bounded short cooldown for per-request token ceiling (OTPM/TPM) 429 responses."""
    if retry_after_dt is not None:
        ra_s = (retry_after_dt - current).total_seconds()
        if 0 <= ra_s <= PAYLOAD_RETRY_AFTER_MAX_SECONDS:
            return retry_after_dt
    if header_reset is not None:
        hw_s = (header_reset - current).total_seconds()
        if 0 < hw_s <= PAYLOAD_COOLDOWN_SECONDS:
            return header_reset
    secs = min(
        PAYLOAD_COOLDOWN_SECONDS,
        spec.window_seconds if spec and spec.window_seconds else PAYLOAD_COOLDOWN_SECONDS,
    )
    return current + timedelta(seconds=secs)


__all__ = [
    "HTTP_PAYMENT_REQUIRED",
    "LEARNED_LIMIT_RE",
    "LONG_WINDOW_RE",
    "MAX_BURST_COOLDOWN_SECONDS",
    "MIN_BURST_COOLDOWN_SECONDS",
    "PAYLOAD_COOLDOWN_SECONDS",
    "PAYLOAD_LIMIT_RE",
    "PAYLOAD_RETRY_AFTER_MAX_SECONDS",
    "SHORT_HEADER_CEILING_SECONDS",
    "SHORT_WINDOW_RE",
    "TIER_UNAVAILABLE_RE",
    "extract_body_limit",
    "extract_header_reset",
    "header_remaining_requests",
    "is_rpd_window",
    "lower_headers",
    "payload_target_reset",
]
