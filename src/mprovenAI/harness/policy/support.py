"""Shared JSON, timestamp, text, and numeric helpers for runtime policy modules."""

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def _utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp string with trailing Z."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_json_dict(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Defensively read a UTF-8 JSON object from disk without raising exceptions."""
    if not path.is_file():
        return None, f"catalog file missing: {path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"malformed or unreadable JSON ({path}): {exc}"
    if not isinstance(data, dict):
        return None, f"expected JSON object at root ({path})"
    return data, None


def _flatten_payload_text(payload: Any) -> str:
    """Flatten string fields and nested string collections into searchable text."""
    if isinstance(payload, str):
        return payload
    if isinstance(payload, Mapping):
        chunks = [_flatten_payload_text(value) for value in payload.values()]
        return " ".join(chunk for chunk in chunks if chunk)
    if isinstance(payload, Sequence) and not isinstance(payload, bytes | bytearray):
        chunks = [_flatten_payload_text(item) for item in payload]
        return " ".join(chunk for chunk in chunks if chunk)
    return ""


def _extract_penalty(entry: Mapping[str, Any] | None, key: str) -> float | None:
    """Extract a non-positive numeric RL penalty from a catalog entry when present."""
    if not isinstance(entry, Mapping):
        return None
    raw = entry.get(key)
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        return min(0.0, float(raw))
    return None


def _non_negative_int_or_default(value: Any, default: int) -> int:
    """Return non-negative integer ``value`` (excluding booleans) or ``default``."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return default


def _non_blank_str(value: Any) -> str | None:
    """Return stripped non-blank string or None."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _clean_string_list(values: Sequence[str], *, deduplicate: bool = False) -> list[str]:
    """Return non-empty strings from ``values`` with optional order-preserving deduplication."""
    items = list(dict.fromkeys(values)) if deduplicate else list(values)
    return [str(item) for item in items if str(item)]
