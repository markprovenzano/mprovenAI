"""Shared JSON, timestamp, text, and numeric helpers for runtime policy modules."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks.shard_loader import load_catalog_payload


def _utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp string with trailing Z."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_json_dict(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Defensively read a UTF-8 JSON object from a single file or domain shard folder."""
    return load_catalog_payload(path)


def _iter_payload_strings(payload: Any) -> list[str]:
    """Collect individual non-empty string leaf values from nested mappings and sequences."""
    if isinstance(payload, str):
        return [payload] if payload else []
    if isinstance(payload, Mapping):
        chunks: list[str] = []
        for value in payload.values():
            chunks.extend(_iter_payload_strings(value))
        return chunks
    if isinstance(payload, Sequence) and not isinstance(payload, bytes | bytearray):
        chunks = []
        for item in payload:
            chunks.extend(_iter_payload_strings(item))
        return chunks
    return []


def _flatten_payload_text(payload: Any) -> str:
    """Flatten string fields and nested string collections into searchable text."""
    return " ".join(_iter_payload_strings(payload))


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
