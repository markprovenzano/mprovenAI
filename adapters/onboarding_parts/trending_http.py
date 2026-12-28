"""Stdlib HTTP JSON transport and optional HF Bearer auth helpers for trending scout."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from adapters.contracts import AdapterTransportError, SecretResolver, SecretValue, parse_secret_ref
from adapters.secrets import build_default_secret_resolver_registry
from adapters.transport import (
    DEFAULT_USER_AGENT,
    HttpProbeCallable,
    merge_http_headers,
    urllib_http_get_probe,
)
from adapters.transport_parts.endpoint_vars import (
    scrub_resolved_secrets,
    scrub_resolved_secrets_in_payload,
)
from mprovenAI.harness.runtime_policy import redact_payload_values

# safety-invariant: bounded HTTP timeout for public trending-model discovery feeds
DEFAULT_TRENDING_TIMEOUT_SECONDS = 12
DEFAULT_HF_SECRET_REF = "secret://bitwarden/workspace/huggingface_api_token"

_HTTP_OK_MIN, _HTTP_OK_MAX = 200, 299
_SAFE_URL_SECRET_RE = re.compile(r"([?&](?:token|key|api_key|access_token)=)[^&\s]+", re.IGNORECASE)


def resolve_optional_hf_token(
    *,
    secret_resolver: SecretResolver | None = None,
    preferred_secret_backend: str | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    environment: str = "local",
) -> tuple[SecretValue | None, str, str | None]:
    """Resolve optional read-only HF Bearer token, falling back cleanly to anonymous."""
    parsed = parse_secret_ref(DEFAULT_HF_SECRET_REF)
    backend = (preferred_secret_backend or "").strip() or parsed.adapter_id
    target_ref = f"secret://{backend}/{parsed.scope}/{parsed.key_name}"
    resolver = secret_resolver or build_default_secret_resolver_registry(
        secrets_catalog=secrets_catalog
    )
    try:
        resolved = resolver.resolve(target_ref, environment=environment)
    except (KeyError, PermissionError, ValueError, RuntimeError, OSError):
        return None, "anonymous", None
    if not isinstance(resolved, SecretValue) or not resolved.reveal().strip():
        return None, "anonymous", None
    return resolved, "authenticated", backend


def redact_url(raw_url: str) -> str:
    """Scrub secret-like query parameters from a source URL."""
    return _SAFE_URL_SECRET_RE.sub(r"\1[REDACTED_SECRET]", raw_url.strip())


def safe_float(value: Any) -> float | None:
    """Parse a finite numeric value into float, returning None when absent or invalid."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def safe_int(value: Any) -> int:
    """Parse a non-negative integer count with zero fallback."""
    parsed = safe_float(value)
    return max(0, int(parsed)) if parsed is not None else 0


def clean_tags(raw: Any) -> list[str]:
    """Normalize a JSON tag list into trimmed non-empty strings."""
    return [str(t).strip() for t in raw if str(t).strip()] if isinstance(raw, list) else []


def as_map(raw: Any) -> Mapping[str, Any]:
    """Return ``raw`` when it is a Mapping, else an empty mapping."""
    return raw if isinstance(raw, Mapping) else {}


def source_status(  # noqa: PLR0913
    source: str,
    status: str,
    http_status: int | None,
    count: int,
    detail: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Construct a redacted per-source fetch status dictionary."""
    return {
        "source": source,
        "status": status,
        "http_status": http_status,
        "count": count,
        "detail": detail,
        **extra,
    }


def fetch_json_endpoint(
    url: str,
    *,
    http_transport: HttpProbeCallable | None = None,
    extra_headers: Mapping[str, str] | None = None,
    timeout_seconds: int = DEFAULT_TRENDING_TIMEOUT_SECONDS,
    resolved_secrets: Sequence[SecretValue] = (),
) -> tuple[Any | None, int | None, str | None]:
    """Fetch a public JSON endpoint with non-urllib User-Agent and secret/PII scrubbing."""
    transport = http_transport or urllib_http_get_probe
    headers = merge_http_headers(
        {"Accept": "application/json"}, extra_headers, user_agent=DEFAULT_USER_AGENT
    )
    try:
        response = transport(url, headers, max(1, int(timeout_seconds)))
    except (AdapterTransportError, OSError, ValueError) as exc:
        scrubbed = scrub_resolved_secrets(str(exc), resolved_secrets)
        return None, None, str(redact_payload_values(scrubbed, redact_pii=True))[:200]
    code = int(response.status_code)
    if not (_HTTP_OK_MIN <= code <= _HTTP_OK_MAX):
        excerpt = scrub_resolved_secrets(response.body[:160], resolved_secrets)
        detail = f"HTTP {code}: {excerpt}".strip(": ")
        return None, code, str(redact_payload_values(detail, redact_pii=True))
    try:
        parsed = json.loads(response.body)
    except (TypeError, json.JSONDecodeError):
        return None, code, "response body is non-JSON"
    scrubbed_payload = scrub_resolved_secrets_in_payload(parsed, resolved_secrets)
    return redact_payload_values(scrubbed_payload, redact_pii=True), code, None


__all__ = [
    "DEFAULT_HF_SECRET_REF",
    "DEFAULT_TRENDING_TIMEOUT_SECONDS",
    "as_map",
    "clean_tags",
    "fetch_json_endpoint",
    "redact_url",
    "resolve_optional_hf_token",
    "safe_float",
    "safe_int",
    "source_status",
]
