"""Case-insensitive capture of catalog-pattern rate-limit response headers."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from adapters.quota_parts.admission_policy import load_admission_policy
from adapters.quota_parts.policy import AimdPolicy, active_header_patterns
from adapters.quota_parts.trickle import (
    active_aimd_policy_or_default,
    seconds_from_header_value,
)
from mprovenAI.harness.runtime_policy import redact_sensitive_text

# safety-invariant: Unix epoch vs relative duration boundary (1e9 s)
_UNIX_TIMESTAMP_FLOOR = 1_000_000_000

_BLOCKED_HEADER_NAMES = frozenset(
    {"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key"}
)
DAILY_QUOTA_CAP_SCOPE = "daily_quota_cap"
DAILY_QUOTA_COOLDOWN_SECONDS = float(active_aimd_policy_or_default().daily_quota_cooldown_seconds)
_DAILY_QUOTA_MARKERS: tuple[str, ...] = (
    "per day",
    "daily limit",
    "daily quota",
    "daily cap",
    "requests per day",
    "tokens per day",
    "free tier",
    "free-tier",
    "exceeded your current quota",
    "quota exceeded",
    "quota exhausted",
    "24 hours",
    "24h limit",
    "resets tomorrow",
)
_DAILY_QUOTA_TOKEN_RE = re.compile(r"\b(?:rpd|tpd)\b", re.IGNORECASE)
_SHORT_TOKEN_FAULT_RE = re.compile(
    r"request too large|expected output tokens exceed|output tokens per minute|"
    r"tokens per minute|\b(?:tpm|otpm)\b|\blimit\s+[0-9][0-9,]*\s*,\s*requested\s+[0-9][0-9,]*",
    re.IGNORECASE,
)
_SHORT_TOKEN_RESET_CAP_SECONDS = 120  # safety-invariant: max token reset on per-request token fault


def is_short_token_rate_limit(body: str | None) -> bool:
    """Return True when a 429 body explicitly names TPM/OTPM or per-request token limits."""
    return isinstance(body, str) and bool(body.strip()) and bool(_SHORT_TOKEN_FAULT_RE.search(body))


def detect_quota_exhaustion_scope(body: str | None) -> str | None:
    """Classify daily or free-tier quota exhaustion signals from redacted 429 response text."""
    if not isinstance(body, str) or not body.strip():
        return None
    lowered = body.lower()
    if any(marker in lowered for marker in _DAILY_QUOTA_MARKERS):
        return DAILY_QUOTA_CAP_SCOPE
    if _DAILY_QUOTA_TOKEN_RE.search(lowered):
        return DAILY_QUOTA_CAP_SCOPE
    return None


def _opt_int_val(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def explicit_header_reset_seconds(observation: Mapping[str, Any], now: float) -> float | None:
    """Return explicit finite reset seconds from provider headers, or None when absent."""
    if str(observation.get("quota_source") or "") != "provider_header":
        return None
    retry_after = _opt_int_val(observation.get("retry_after_seconds"))
    if retry_after is not None and retry_after >= 0:
        return float(retry_after)
    reset_val = _opt_int_val(observation.get("reset_value"))
    if reset_val is not None and reset_val >= 0:
        if reset_val >= _UNIX_TIMESTAMP_FLOOR:
            return max(0.0, float(reset_val) - now)
        return float(reset_val)
    return None


def is_short_window_provider_header(
    observation: Mapping[str, Any],
    *,
    now: float,
    daily_header_min_seconds: float | None = None,
) -> bool:
    """Return True when live provider headers report a finite reset below daily cap threshold."""
    explicit = explicit_header_reset_seconds(observation, now)
    if explicit is None:
        return False
    min_daily = (
        float(load_admission_policy().daily_header_min_seconds)
        if daily_header_min_seconds is None
        else max(1.0, float(daily_header_min_seconds))
    )
    return explicit < min_daily


def resolve_effective_quota_cap_scope(
    observation: Mapping[str, Any],
    body: str | None = None,
    *,
    now: float = 0.0,
    daily_header_min_seconds: float | None = None,
) -> str | None:
    """Resolve ``quota_cap_scope``, keeping short provider reset headers out of daily lockouts."""
    if observation.get("short_token_fault") or is_short_token_rate_limit(body):
        return None
    if is_short_window_provider_header(
        observation, now=now, daily_header_min_seconds=daily_header_min_seconds
    ):
        return None
    raw_scope = observation.get("quota_cap_scope")
    if isinstance(raw_scope, str) and raw_scope.strip():
        return raw_scope.strip()
    return detect_quota_exhaustion_scope(body)


def updated_quota_cap_scope(
    existing: str | None,
    observation: Mapping[str, Any],
    *,
    now: float,
    daily_header_min_seconds: float | None = None,
) -> str | None:
    """Return next durable ``quota_cap_scope``, clearing daily cap on short provider headers."""
    resolved = resolve_effective_quota_cap_scope(
        observation, now=now, daily_header_min_seconds=daily_header_min_seconds
    )
    if resolved:
        return resolved
    if is_short_window_provider_header(
        observation, now=now, daily_header_min_seconds=daily_header_min_seconds
    ):
        return None
    return existing


def _reset_delay_seconds(val: int | None, now: float) -> float | None:
    if val is None or val < 0:
        return None
    return max(0.0, float(val) - now) if val >= _UNIX_TIMESTAMP_FLOOR else float(val)


def _opt_nonneg_retry(observation: Mapping[str, Any]) -> float | None:
    raw = observation.get("retry_after_seconds")
    if isinstance(raw, int | float) and not isinstance(raw, bool) and raw >= 0:
        return float(raw)
    return None


def header_reset_delay(observation: Mapping[str, Any], policy: AimdPolicy, now: float) -> float:
    """Resolve proactive reset wait seconds from live response headers or catalog fallback."""
    if (retry_s := _opt_nonneg_retry(observation)) is not None:
        return retry_s
    fallback = float(policy.default_cooldown_seconds)
    rem_req = _opt_int_val(observation.get("remaining_requests"))
    rem_tok = _opt_int_val(observation.get("remaining_tokens"))
    rst_tok = _reset_delay_seconds(_opt_int_val(observation.get("reset_tokens_seconds")), now)
    if observation.get("short_token_fault"):
        if (
            rst_tok is not None
            and rst_tok <= _SHORT_TOKEN_RESET_CAP_SECONDS
            and (rem_tok is None or rem_tok == 0)
        ):
            return rst_tok
        return fallback
    if rem_req is not None and rem_req > 0:
        return rst_tok if (rem_tok == 0 and rst_tok is not None) else fallback
    reset_s = _reset_delay_seconds(_opt_int_val(observation.get("reset_value")), now)
    return reset_s if reset_s is not None else fallback


def adapted_success_concurrency(
    current: int,
    policy: AimdPolicy,
    remaining_requests: int | None,
    remaining_tokens: int | None,
) -> int:
    """Adapt pool or bucket concurrency dynamically from live header headroom."""
    if remaining_requests == 0 or remaining_tokens == 0:
        return policy.min_concurrency
    if remaining_requests == 1:
        return max(policy.min_concurrency, min(current, policy.max_concurrency))
    grown = min(policy.max_concurrency, current + policy.additive_increase_step)
    if remaining_requests is not None and remaining_requests > 1:
        return max(policy.min_concurrency, min(grown, remaining_requests))
    return grown


def escalated_pressure_cooldown_seconds(
    base_delay: float,
    *,
    default_cooldown_seconds: int,
    consecutive_pressure: int,
    quota_cap_scope: str | None = None,
    policy: AimdPolicy | None = None,
) -> float:
    """Escalate cooldown across repeated 429 streaks and daily free-tier quota caps."""
    pol = active_aimd_policy_or_default(policy)
    clean_base = max(0.0, float(base_delay))
    streak = max(1, int(consecutive_pressure))
    if quota_cap_scope == DAILY_QUOTA_CAP_SCOPE:
        scaled_daily = pol.daily_quota_cooldown_seconds * (2 ** min(streak - 1, 3))
        return max(clean_base, min(pol.daily_quota_max_cooldown_seconds, scaled_daily))
    if streak >= pol.repeated_pressure_threshold:
        floor_step = max(
            clean_base,
            float(max(0, int(default_cooldown_seconds))),
            pol.repeated_429_min_step_seconds,
        )
        scaled = floor_step * (4 ** min(streak - 1, 4))
        return max(clean_base, min(pol.repeated_429_max_cooldown_seconds, scaled))
    return clean_base


def header_pattern_matches(name: str, pattern: str) -> bool:
    """Return True when ``name`` matches a case-insensitive catalog header pattern."""
    candidate = name.strip().lower()
    rule = pattern.strip().lower()
    if not candidate or not rule or candidate in _BLOCKED_HEADER_NAMES:
        return False
    if rule.endswith("*"):
        prefix = rule[:-1]
        return bool(prefix) and candidate.startswith(prefix)
    return candidate == rule


def capture_rate_limit_headers(
    headers: Mapping[str, str] | None,
    patterns: tuple[str, ...] | list[str],
) -> dict[str, str]:
    """Return response headers that match ``patterns``, omitting auth and cookie names."""
    if not isinstance(headers, Mapping) or not patterns:
        return {}
    captured: dict[str, str] = {}
    for raw_name, raw_value in headers.items():
        name = str(raw_name).strip()
        if any(header_pattern_matches(name, pattern) for pattern in patterns):
            captured[name] = str(raw_value).strip()
    return captured


def capture_live_rate_limit_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    """Capture rate-limit headers using the active catalog header-name patterns."""
    patterns = active_header_patterns() or active_aimd_policy_or_default().header_name_patterns
    return capture_rate_limit_headers(headers, patterns)


def sanitize_quota_response_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    """Return redacted allowlisted quota headers, stripping blocked auth/cookie headers."""
    captured = capture_live_rate_limit_headers(headers)
    return {
        name: redact_sensitive_text(value, redact_pii=True)
        for name, value in captured.items()
        if name.strip().lower() not in _BLOCKED_HEADER_NAMES
    }


def _metric_suffix(lowered: str, prefix: str, default: str = "other") -> str:
    if "token" in lowered:
        return f"{prefix}_tokens"
    return f"{prefix}_requests" if "request" in lowered else default


def _classify_header(name: str) -> str:
    lowered = name.strip().lower()
    if lowered == "retry-after":
        return "retry_after"
    if "reset" in lowered:
        return _metric_suffix(lowered, "reset", default="reset")
    if "remaining" in lowered:
        return _metric_suffix(lowered, "remaining")
    if "-limit-" in lowered or lowered.endswith("-limit"):
        return _metric_suffix(lowered, "limit")
    return "other"


def _named_int(headers: Mapping[str, str], classifier: str) -> int | None:
    for name, value in headers.items():
        if _classify_header(name) != classifier:
            continue
        text = value.strip()
        if text.isdigit():
            return int(text)
    return None


def _named_seconds(
    headers: Mapping[str, str], classifier: str, *, now: datetime | None
) -> int | None:
    for name, value in headers.items():
        if (
            _classify_header(name) == classifier
            and (parsed := seconds_from_header_value(value, now=now)) is not None
        ):
            return parsed
    return None


def _select_reset_value(
    rem_req: int | None,
    rem_tok: int | None,
    rst_req: int | None,
    rst_tok: int | None,
    rst_gen: int | None,
) -> int | None:
    if rem_tok == 0 and rst_tok is not None:
        return rst_tok
    if rem_req == 0 and rst_req is not None:
        return rst_req
    if rst_gen is not None:
        return rst_gen
    return rst_req if rst_req is not None else rst_tok


def parse_quota_headers(
    headers: Mapping[str, str] | None,
    patterns: tuple[str, ...] | list[str],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build a redacted quota observation from headers that match ``patterns``."""
    captured = capture_rate_limit_headers(headers, patterns)
    rem_req, rem_tok = (
        _named_int(captured, "remaining_requests"),
        _named_int(captured, "remaining_tokens"),
    )
    rst_req = _named_seconds(captured, "reset_requests", now=now)
    rst_tok = _named_seconds(captured, "reset_tokens", now=now)
    rst_gen = _named_seconds(captured, "reset", now=now)
    return {
        "quota_source": "provider_header" if captured else "catalog_fallback",
        "limit_requests": _named_int(captured, "limit_requests"),
        "limit_tokens": _named_int(captured, "limit_tokens"),
        "remaining_requests": rem_req,
        "remaining_tokens": rem_tok,
        "retry_after_seconds": _named_seconds(captured, "retry_after", now=now),
        "reset_value": _select_reset_value(rem_req, rem_tok, rst_req, rst_tok, rst_gen),
        "reset_requests_seconds": rst_req,
        "reset_tokens_seconds": rst_tok,
        "pressure": False,
    }
