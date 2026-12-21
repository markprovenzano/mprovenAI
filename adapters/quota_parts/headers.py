"""Case-insensitive capture of catalog-pattern rate-limit response headers."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

from adapters.quota_parts.policy import active_header_patterns

_BLOCKED_HEADER_NAMES = frozenset(
    {"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key"}
)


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
    return capture_rate_limit_headers(headers, active_header_patterns())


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
