"""Response-body parsing, token accounting, and redacted excerpts."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from adapters.contracts import REDACTED_SECRET_PLACEHOLDER, ModelInvocationRequest

from .constants import _CODE_FENCE_RE, _SECRET_LIKE_RE, MAX_RAW_TEXT_CHARS, TOKENS_PER_MILLION

_THINK_BLOCK_RE = re.compile(r"<think>([\s\S]*?)</think>", re.IGNORECASE)


def _strip_think_blocks(content: str) -> str:
    """Remove leading or inline reasoning ``<think>...</think>`` blocks ahead of JSON parsing."""
    return _THINK_BLOCK_RE.sub("", content).strip()


def _usage_reasoning_tokens(envelope: Mapping[str, Any]) -> int:
    """Extract provider-reported reasoning tokens from the ``usage`` block."""
    usage = envelope.get("usage")
    if not isinstance(usage, Mapping):
        return 0
    details = usage.get("completion_tokens_details")
    if isinstance(details, Mapping):
        reported = _non_negative_int(details.get("reasoning_tokens"))
        if reported > 0:
            return reported
    return _non_negative_int(usage.get("reasoning_tokens"))


def _reasoning_content_text(envelope: Mapping[str, Any]) -> str:
    """Return non-empty ``choices[0].message.reasoning_content`` when present."""
    choices = envelope.get("choices")
    if not (isinstance(choices, list) and choices and isinstance(choices[0], Mapping)):
        return ""
    message = choices[0].get("message")
    rc = message.get("reasoning_content") if isinstance(message, Mapping) else None
    return rc.strip() if isinstance(rc, str) else ""


def _extract_reasoning_tokens(envelope: Mapping[str, Any], content: Any = None) -> int:
    """Extract reported or estimated reasoning/thinking token overhead from a response envelope."""
    if reported := _usage_reasoning_tokens(envelope):
        return reported
    if rc := _reasoning_content_text(envelope):
        return max(1, len(rc) // 4)
    if isinstance(content, str) and "<think>" in content.lower():
        chars = sum(len(match.group(1).strip()) for match in _THINK_BLOCK_RE.finditer(content))
        if chars > 0:
            return max(1, chars // 4)
    return 0


def _redact_raw_excerpt(text: str) -> str:
    """Redact secret-like tokens and bound length for safe diagnostic storage."""
    redacted = _SECRET_LIKE_RE.sub(REDACTED_SECRET_PLACEHOLDER, text)
    if len(redacted) <= MAX_RAW_TEXT_CHARS:
        return redacted
    return f"{redacted[:MAX_RAW_TEXT_CHARS]}..."


def _strip_json_fence(content: str) -> str:
    """Remove optional surrounding markdown JSON code fences from model text."""
    stripped = content.strip()
    match = _CODE_FENCE_RE.match(stripped)
    return match.group(1).strip() if match is not None else stripped


def _non_negative_int(value: Any) -> int:
    """Return a non-negative integer excluding booleans, defaulting to zero."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


def _extract_content_and_usage(envelope: Mapping[str, Any]) -> tuple[Any, int, int]:
    """Extract completion content and token counts from OpenAI-compatible or native JSON."""
    usage = envelope.get("usage")
    in_tokens = 0
    out_tokens = 0
    if isinstance(usage, Mapping):
        in_tokens = _non_negative_int(usage.get("prompt_tokens"))
        out_tokens = _non_negative_int(usage.get("completion_tokens"))
    else:
        in_tokens = _non_negative_int(envelope.get("prompt_eval_count"))
        out_tokens = _non_negative_int(envelope.get("eval_count"))

    choices = envelope.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
        message = choices[0].get("message")
        if isinstance(message, Mapping) and "content" in message:
            return message["content"], in_tokens, out_tokens
        if "text" in choices[0]:
            return choices[0]["text"], in_tokens, out_tokens

    message = envelope.get("message")
    if isinstance(message, Mapping) and "content" in message:
        return message["content"], in_tokens, out_tokens

    return envelope, in_tokens, out_tokens


def _parse_delta_payload(content: Any) -> dict[str, Any]:
    """Parse completion content (mapping or JSON string) into a step-decision dict."""
    if isinstance(content, Mapping):
        return dict(content)
    if not isinstance(content, str) or not content.strip():
        raise ValueError("model response content is empty or unsupported")
    cleaned = _strip_json_fence(_strip_think_blocks(content))
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ValueError(f"model response content is invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("model response JSON must decode to an object")
    return parsed


def _estimate_response_cost(
    request: ModelInvocationRequest,
    input_tokens: int,
    output_tokens: int,
) -> float:
    """Compute estimated USD cost from catalog pricing rates on ``request``."""
    cost = (
        input_tokens * max(0.0, request.cost_per_1m_input)
        + output_tokens * max(0.0, request.cost_per_1m_output)
    ) / TOKENS_PER_MILLION
    return round(cost, 8)


def _parse_retry_after_seconds(headers: Mapping[str, str] | None) -> int | None:
    """Extract an optional non-negative integer ``Retry-After`` header duration in seconds."""
    if not isinstance(headers, Mapping):
        return None
    for key, value in headers.items():
        if str(key).strip().lower() == "retry-after":
            cleaned = str(value).strip()
            if cleaned.isdigit():
                return int(cleaned)
    return None


_UUID_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _discovered_listing_items(parsed: Mapping[str, Any]) -> list[Any]:
    for key in ("data", "models", "result"):
        items = parsed.get(key)
        if isinstance(items, list):
            return items
    return []


def _looks_like_model_slug(value: str) -> bool:
    cleaned = value.strip()
    return bool(cleaned) and (cleaned.startswith("@") or "/" in cleaned or ":" in cleaned)


def _discovered_model_id(entry: Mapping[str, Any]) -> str | None:
    ident = entry.get("id")
    name = entry.get("name")
    ident_txt = ident.strip() if isinstance(ident, str) else ""
    name_txt = name.strip() if isinstance(name, str) else ""
    if ident_txt and _UUID_ID_RE.match(ident_txt) and _looks_like_model_slug(name_txt):
        return name_txt
    fallback = ident_txt or name_txt or str(entry.get("model") or "").strip()
    return fallback or None


def _extract_discovered_model_ids(raw_body: str) -> list[str]:
    """Extract discovered model IDs from ``/models``, ``/tags``, or ``result`` listings."""
    try:
        parsed = json.loads(raw_body)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, Mapping):
        return []
    discovered: list[str] = []
    for entry in _discovered_listing_items(parsed):
        if not isinstance(entry, Mapping):
            continue
        if ident := _discovered_model_id(entry):
            discovered.append(ident)
    return discovered


def _extract_discovered_model_metadata(raw_body: str) -> dict[str, dict[str, Any]]:
    """Extract compact per-model modality metadata from ``/models`` responses."""
    from adapters.eval_parts.modality_metadata import (  # noqa: PLC0415
        extract_compact_model_metadata,
    )

    try:
        parsed = json.loads(raw_body)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, Mapping):
        return {}
    meta_map: dict[str, dict[str, Any]] = {}
    for entry in _discovered_listing_items(parsed):
        if not isinstance(entry, Mapping):
            continue
        ident = _discovered_model_id(entry)
        if ident and (compact := extract_compact_model_metadata(entry)):
            meta_map[ident] = compact
    return meta_map
