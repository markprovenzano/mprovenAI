"""Case-insensitive capture of catalog-pattern rate-limit response headers."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

from adapters.quota_parts.admission_policy import load_admission_policy
from adapters.quota_parts.policy import AimdPolicy, active_header_patterns
from adapters.quota_parts.trickle import active_aimd_policy_or_default
from mprovenAI.harness.runtime_policy import redact_sensitive_text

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


def header_reset_delay(observation: Mapping[str, Any], policy: AimdPolicy, now: float) -> float:
    """Resolve proactive reset wait seconds from live response headers or catalog fallback."""
    raw_retry = observation.get("retry_after_seconds")
    if isinstance(raw_retry, int | float) and not isinstance(raw_retry, bool) and raw_retry >= 0:
        return float(raw_retry)
    reset_val = _opt_int_val(observation.get("reset_value"))
    if reset_val is not None and reset_val >= 0:
        if reset_val >= _UNIX_TIMESTAMP_FLOOR:
            return max(0.0, float(reset_val) - now)
        return float(reset_val)
    return float(policy.default_cooldown_seconds)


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


def _classify_header(name: str) -> str:
    lowered = name.strip().lower()
    if lowered == "retry-after":
        return "retry_after"
    if "reset" in lowered:
        return "reset"
    if "remaining" in lowered:
        return (
            "remaining_tokens"
            if "token" in lowered
            else ("remaining_requests" if "request" in lowered else "other")
        )
    if "-limit-" in lowered or lowered.endswith("-limit"):
        return (
            "limit_tokens"
            if "token" in lowered
            else ("limit_requests" if "request" in lowered else "other")
        )
    return "other"


def _named_int(headers: Mapping[str, str], classifier: str) -> int | None:
    for name, value in headers.items():
        if _classify_header(name) != classifier:
            continue
        text = value.strip()
        if text.isdigit():
            return int(text)
    return None


_UNIT_SECONDS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}


def _match_unit(text: str, index: int) -> str | None:
    for unit in ("ms", "h", "m", "s"):
        if text.startswith(unit, index):
            return unit
    return None


def duration_to_seconds(text: str) -> int | None:
    """Parse a non-negative duration such as ``6s``, ``500ms``, ``1m30s``, or ``2m``."""
    raw = text.strip().lower()
    if not raw:
        return None
    if raw.isdigit():
        return int(raw)
    total = 0.0
    index = 0
    saw_unit = False
    while index < len(raw):
        start = index
        while index < len(raw) and raw[index].isdigit():
            index += 1
        if index == start or index >= len(raw):
            return None
        unit = _match_unit(raw, index)
        if unit is None:
            return None
        total += int(raw[start:index]) * _UNIT_SECONDS[unit]
        index += len(unit)
        saw_unit = True
    if not saw_unit:
        return None
    return max(0, math.ceil(total))


def _http_date_delay(text: str, now: datetime) -> int | None:
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    current = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    return max(0, math.ceil((parsed - current).total_seconds()))


def seconds_from_header_value(value: str, *, now: datetime | None = None) -> int | None:
    """Convert an integer, duration, or HTTP-date header value into whole seconds."""
    text = value.strip()
    if not text:
        return None
    duration = duration_to_seconds(text)
    if duration is not None:
        return duration
    return _http_date_delay(text, now or datetime.now(UTC))


def _named_seconds(
    headers: Mapping[str, str], classifier: str, *, now: datetime | None
) -> int | None:
    for name, value in headers.items():
        if _classify_header(name) != classifier:
            continue
        parsed = seconds_from_header_value(value, now=now)
        if parsed is not None:
            return parsed
    return None


def parse_quota_headers(
    headers: Mapping[str, str] | None,
    patterns: tuple[str, ...] | list[str],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build a redacted quota observation from headers that match ``patterns``."""
    captured = capture_rate_limit_headers(headers, patterns)
    return {
        "quota_source": "provider_header" if captured else "catalog_fallback",
        "limit_requests": _named_int(captured, "limit_requests"),
        "limit_tokens": _named_int(captured, "limit_tokens"),
        "remaining_requests": _named_int(captured, "remaining_requests"),
        "remaining_tokens": _named_int(captured, "remaining_tokens"),
        "retry_after_seconds": _named_seconds(captured, "retry_after", now=now),
        "reset_value": _named_seconds(captured, "reset", now=now),
        "pressure": False,
    }
