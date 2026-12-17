"""Case-insensitive capture of catalog-pattern rate-limit response headers."""

from __future__ import annotations

from collections.abc import Mapping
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
    if "remaining" in lowered and "token" in lowered:
        return "remaining_tokens"
    if "remaining" in lowered and "request" in lowered:
        return "remaining_requests"
    if "reset" in lowered:
        return "reset"
    return "other"


def _named_int(headers: Mapping[str, str], classifier: str) -> int | None:
    for name, value in headers.items():
        if _classify_header(name) != classifier:
            continue
        text = value.strip()
        if text.isdigit():
            return int(text)
    return None


def parse_quota_headers(
    headers: Mapping[str, str] | None,
    patterns: tuple[str, ...] | list[str],
) -> dict[str, Any]:
    """Build a redacted quota observation from headers that match ``patterns``."""
    captured = capture_rate_limit_headers(headers, patterns)
    return {
        "quota_source": "provider_header" if captured else "catalog_fallback",
        "remaining_requests": _named_int(captured, "remaining_requests"),
        "remaining_tokens": _named_int(captured, "remaining_tokens"),
        "retry_after_seconds": _named_int(captured, "retry_after"),
        "reset_value": _named_int(captured, "reset"),
        "pressure": False,
    }
