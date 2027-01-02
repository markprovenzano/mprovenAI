"""Layer 0 pure HTTP header merging, rate-limit sanitization, billing markers, and scrubbing."""

from __future__ import annotations

import contextvars
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib import parse as urllib_parse

from mprovenAI.harness.runtime_policy import redact_sensitive_text

DEFAULT_USER_AGENT = "mprovenAI/0.1.0 (catalog-transport)"
REDACTED_SECRET_PLACEHOLDER = "[REDACTED_SECRET]"
DEFAULT_RESILIENCE_CATALOG_PATH = Path("catalogs/resilience.json")
_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RATE_LIMIT_HEADER_PATTERNS: tuple[str, ...] = ("retry-after", "x-ratelimit-*")
HTTP_PAYMENT_REQUIRED = 402

_BLOCKED_HEADER_NAMES: frozenset[str] = frozenset(
    {"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key"}
)
TIER_UNAVAILABLE_RE = re.compile(
    r"payment required|insufficient credits|insufficient balance|credit balance|"
    r"free tier is not available|not available on the free tier|quota limit is 0|"
    r'limit: 0|"limit":\s*0|limit=0',
    re.IGNORECASE,
)
URL_RE = re.compile(r"https?://[^\s\"'<>)]+", re.IGNORECASE)
RELATIVE_URL_PATH_RE = re.compile(
    r"(?:^|(?<=[\s(\[\"'=,:]))/[a-z0-9._~-]+(?:/[a-z0-9._~-]+)*", re.IGNORECASE
)
_SINGLE_MODEL_429_MARKERS: tuple[str, ...] = (
    "per-model rate limit",
    "per model rate limit",
    "model rate limit",
    "model is temporarily rate-limited",
    "model is currently rate-limited",
    "model is currently rate limited",
    "model is temporarily rate limited",
    "upstream model rate limit",
    "model capacity exceeded",
    "this model is overloaded",
    "model is overloaded",
    "try another model",
    "rate limit for this model",
    "rate-limited for this model",
)
_SINGLE_MODEL_400_MARKERS: tuple[str, ...] = (
    "does not support tools",
    "tool calling is not supported",
    "tools are not supported",
    "not supported by this model",
    "not supported for this model",
    "unsupported modality",
    "does not support vision",
    "does not support images",
    "does not support audio",
    "does not support json_schema",
    "does not support structured output",
    "incompatible with this model",
    "modality not supported",
)
_HARD_BILLING_MARKERS: tuple[str, ...] = (
    "insufficient balance",
    "no resource package",
    "please recharge",
    "billing_not_active",
)
_SOFT_BILLING_BOILERPLATE_MARKERS: tuple[str, ...] = (
    "insufficient_quota",
    "check your plan and billing",
    "billing details",
)
BILLING_EXHAUSTION_MARKERS: tuple[str, ...] = (
    *_HARD_BILLING_MARKERS,
    *_SOFT_BILLING_BOILERPLATE_MARKERS,
)
_RATE_LIMIT_OR_FREE_QUOTA_RE = re.compile(
    r"rate[\s_-]*limit|free[\s_-]*tier|requests per|tokens per|per minute|per day|"
    r"\b(?:rpm|tpm|otpm|rpd|tpd)\b|retry in|limit\s*[:=]\s*[1-9]",
    re.IGNORECASE,
)

LATEST_QUOTA_OBSERVATION: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "mproven_quota_observation", default=None
)


class _HeaderPatternCache:
    patterns: tuple[str, ...] | None = None
    ready: bool = False


def latest_quota_observation() -> dict[str, Any] | None:
    """Return the quota observation recorded by the active exchange, when present."""
    return LATEST_QUOTA_OBSERVATION.get()


def _clean_header_token(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _upsert_header_ci(
    target: dict[str, str],
    keys_by_lower: dict[str, str],
    raw_key: Any,
    raw_val: Any,
) -> None:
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


def _patterns_from_resilience_doc(doc: Mapping[str, Any]) -> tuple[str, ...]:
    entries = doc.get("resilience")
    if not isinstance(entries, list):
        return ()
    for entry in entries:
        if (
            not isinstance(entry, Mapping)
            or str(entry.get("status") or "") != "active"
            or str(entry.get("pacing_mode") or "") != "aimd_adaptive"
        ):
            continue
        gov = entry.get("aimd_governor")
        raw = gov.get("header_name_patterns") if isinstance(gov, Mapping) else None
        if isinstance(raw, list) and raw:
            cleaned = tuple(str(item).strip() for item in raw if str(item).strip())
            if cleaned:
                return cleaned
    return ()


def _resolve_resilience_catalog_path(path: Path) -> Path:
    if path == DEFAULT_RESILIENCE_CATALOG_PATH and not path.is_file():
        repo_path = _REPO_ROOT / DEFAULT_RESILIENCE_CATALOG_PATH
        if repo_path.is_file():
            return repo_path
    return path


def active_rate_limit_header_patterns(
    path: Path = DEFAULT_RESILIENCE_CATALOG_PATH,
) -> tuple[str, ...]:
    """Return active catalog rate-limit header patterns with minimal fail-safe fallback."""
    if path == DEFAULT_RESILIENCE_CATALOG_PATH and _HeaderPatternCache.ready:
        return _HeaderPatternCache.patterns or DEFAULT_RATE_LIMIT_HEADER_PATTERNS
    resolved = _resolve_resilience_catalog_path(path)
    patterns: tuple[str, ...] = ()
    try:
        parsed = json.loads(resolved.read_text(encoding="utf-8"))
        if isinstance(parsed, Mapping):
            patterns = _patterns_from_resilience_doc(parsed)
    except (OSError, json.JSONDecodeError):
        patterns = ()
    if path == DEFAULT_RESILIENCE_CATALOG_PATH and patterns:
        _HeaderPatternCache.patterns = patterns
        _HeaderPatternCache.ready = True
    return patterns or DEFAULT_RATE_LIMIT_HEADER_PATTERNS


def clear_rate_limit_header_pattern_cache() -> None:
    """Clear the cached catalog rate-limit header patterns."""
    _HeaderPatternCache.patterns = None
    _HeaderPatternCache.ready = False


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
    return capture_rate_limit_headers(headers, active_rate_limit_header_patterns())


def sanitize_quota_response_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    """Return redacted allowlisted quota headers, stripping blocked auth/cookie headers."""
    captured = capture_live_rate_limit_headers(headers)
    return {
        name: redact_sensitive_text(value, redact_pii=True)
        for name, value in captured.items()
        if name.strip().lower() not in _BLOCKED_HEADER_NAMES
    }


def strip_urls(text: str) -> str:
    """Remove http/https URLs and relative URL paths so doc links stay off billing heuristics."""
    return RELATIVE_URL_PATH_RE.sub(" ", URL_RE.sub(" ", text))


def is_rate_limit_or_free_quota_text(text: str) -> bool:
    """Return True when non-URL prose contains explicit rate-limit or free-tier quota wording."""
    return bool(text and _RATE_LIMIT_OR_FREE_QUOTA_RE.search(text))


def is_billing_exhaustion_error(detail: str | None, *, status_code: int | None = None) -> bool:
    """Return True when non-URL error prose signals billing or balance exhaustion."""
    if not isinstance(detail, str) or not detail.strip():
        return False
    if status_code == HTTP_PAYMENT_REQUIRED:
        return True
    prose = strip_urls(detail).lower()
    if TIER_UNAVAILABLE_RE.search(prose) or any(m in prose for m in _HARD_BILLING_MARKERS):
        return True
    if any(m in prose for m in _SOFT_BILLING_BOILERPLATE_MARKERS):
        return not is_rate_limit_or_free_quota_text(prose)
    return False


def is_single_model_rate_limit(error_detail: str | None) -> bool:
    """Return True when a 429 body explicitly indicates a single-model limit rather than a pool."""
    if not isinstance(error_detail, str) or not error_detail.strip():
        return False
    lowered = error_detail.lower()
    return any(marker in lowered for marker in _SINGLE_MODEL_429_MARKERS)


def is_single_model_client_incompatibility(error_detail: str | None) -> bool:
    """Return True when a 400/422 body signals single-model modality or tool incompatibility."""
    if not isinstance(error_detail, str) or not error_detail.strip():
        return False
    lowered = error_detail.lower()
    return any(marker in lowered for marker in _SINGLE_MODEL_400_MARKERS)


def _extract_secret_tokens(secrets: Sequence[Any]) -> list[str]:
    tokens: list[str] = []
    for item in secrets:
        reveal = getattr(item, "reveal", None)
        raw = reveal() if callable(reveal) else str(item)
        cleaned = str(raw).strip()
        if not cleaned:
            continue
        tokens.append(cleaned)
        quoted = urllib_parse.quote(cleaned, safe="-._~")
        if quoted and quoted != cleaned:
            tokens.append(quoted)
    return sorted(dict.fromkeys(tokens), key=len, reverse=True)


def scrub_resolved_secrets(text: str, secrets: Sequence[Any]) -> str:
    """Replace any resolved secret values in ``text`` with ``[REDACTED_SECRET]``."""
    if not text or not secrets:
        return text
    scrubbed = text
    for token in _extract_secret_tokens(secrets):
        scrubbed = scrubbed.replace(token, REDACTED_SECRET_PLACEHOLDER)
    return scrubbed


def _scrub_node(node: Any, tokens: Sequence[str]) -> Any:
    if isinstance(node, str):
        out = node
        for token in tokens:
            out = out.replace(token, REDACTED_SECRET_PLACEHOLDER)
        return out
    if isinstance(node, Mapping):
        return {k: _scrub_node(v, tokens) for k, v in node.items()}
    if isinstance(node, list):
        return [_scrub_node(v, tokens) for v in node]
    if isinstance(node, tuple):
        return tuple(_scrub_node(v, tokens) for v in node)
    return node


def scrub_resolved_secrets_in_payload(payload: Any, secrets: Sequence[Any]) -> Any:
    """Recursively scrub resolved secret values across nested dicts, lists, and strings."""
    tokens = _extract_secret_tokens(secrets) if secrets else []
    return _scrub_node(payload, tokens) if tokens else payload


__all__ = [
    "BILLING_EXHAUSTION_MARKERS",
    "DEFAULT_RATE_LIMIT_HEADER_PATTERNS",
    "DEFAULT_RESILIENCE_CATALOG_PATH",
    "DEFAULT_USER_AGENT",
    "HTTP_PAYMENT_REQUIRED",
    "LATEST_QUOTA_OBSERVATION",
    "REDACTED_SECRET_PLACEHOLDER",
    "RELATIVE_URL_PATH_RE",
    "TIER_UNAVAILABLE_RE",
    "URL_RE",
    "_BLOCKED_HEADER_NAMES",
    "active_rate_limit_header_patterns",
    "capture_live_rate_limit_headers",
    "capture_rate_limit_headers",
    "clear_rate_limit_header_pattern_cache",
    "header_pattern_matches",
    "is_billing_exhaustion_error",
    "is_rate_limit_or_free_quota_text",
    "is_single_model_client_incompatibility",
    "is_single_model_rate_limit",
    "latest_quota_observation",
    "merge_http_headers",
    "sanitize_quota_response_headers",
    "scrub_resolved_secrets",
    "scrub_resolved_secrets_in_payload",
    "strip_urls",
]
