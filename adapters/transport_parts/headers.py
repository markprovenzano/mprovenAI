"""Case-insensitive HTTP header merging with an explicit User-Agent."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .constants import DEFAULT_USER_AGENT


def _normalize_default_headers(default_headers: Mapping[str, str] | None) -> dict[str, str]:
    """Normalize an optional mapping of default HTTP headers into clean non-blank pairs."""
    if not isinstance(default_headers, Mapping):
        return {}
    return {
        str(k).strip(): str(v).strip()
        for k, v in default_headers.items()
        if str(k).strip() and str(v).strip()
    }


def _clean_header_token(value: Any) -> str | None:
    """Return a trimmed non-empty header name or value string, else None."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _upsert_header_ci(
    target: dict[str, str],
    keys_by_lower: dict[str, str],
    raw_key: Any,
    raw_val: Any,
) -> None:
    """Insert or overwrite one HTTP header using case-insensitive key deduplication."""
    key = _clean_header_token(raw_key)
    val = _clean_header_token(raw_val)
    if key is None or val is None:
        return
    lower = key.lower()
    prior = keys_by_lower.get(lower)
    if prior is not None and prior != key:
        target.pop(prior, None)
    target[key] = val
    keys_by_lower[lower] = key


def merge_http_headers(
    *header_maps: Mapping[str, str] | None,
    user_agent: str | None = None,
    default_user_agent: str = DEFAULT_USER_AGENT,
) -> dict[str, str]:
    """Merge ordered HTTP header layers and ensure an explicit non-urllib ``User-Agent``."""
    merged: dict[str, str] = {}
    keys_by_lower: dict[str, str] = {}
    for layer in header_maps:
        if not isinstance(layer, Mapping):
            continue
        for key, value in layer.items():
            _upsert_header_ci(merged, keys_by_lower, key, value)
    explicit_ua = _clean_header_token(user_agent)
    if explicit_ua is not None:
        _upsert_header_ci(merged, keys_by_lower, "User-Agent", explicit_ua)
    elif "user-agent" not in keys_by_lower:
        fallback_ua = _clean_header_token(default_user_agent)
        if fallback_ua is not None:
            _upsert_header_ci(merged, keys_by_lower, "User-Agent", fallback_ua)
    return merged
