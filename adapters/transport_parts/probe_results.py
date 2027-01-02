"""Redacted reachability-probe result records and ordered candidate execution."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.contracts import AdapterTransportError

from .constants import (
    HTTP_FORBIDDEN,
    HTTP_OK_MAX,
    HTTP_OK_MIN,
    HTTP_UNAUTHORIZED,
    PROBE_FALLBACK_STATUS_CODES,
    HttpProbeCallable,
    HttpTransportResponse,
)
from .parsing import (
    _extract_discovered_model_ids,
    _extract_discovered_model_metadata,
    _redact_raw_excerpt,
)
from .status import _is_waf_or_user_agent_block


def _build_probe_failure_guidance(
    model_id: str,
    *,
    last_url: str,
    status_code: int,
    attempted_urls: Sequence[str],
    safe_body: str = "",
) -> str:
    """Return clear, affirmative remediation guidance for a non-2xx reachability probe."""
    if _is_waf_or_user_agent_block(status_code, safe_body):
        return (
            f"Model slot {model_id!r} returned HTTP 403 at {last_url} matching a gateway or "
            "User-Agent block (such as Cloudflare Error 1010); verify user_agent and "
            "default_headers in catalogs/models.json alongside your external secret:// reference."
        )
    if status_code in {HTTP_UNAUTHORIZED, HTTP_FORBIDDEN}:
        return (
            f"Model slot {model_id!r} returned HTTP {status_code} at {last_url}; "
            "verify the configured secret:// reference and external secret backend in "
            "catalogs/secrets.json."
        )
    if status_code in PROBE_FALLBACK_STATUS_CODES:
        tried = ", ".join(attempted_urls)
        return (
            f"Model slot {model_id!r} returned HTTP {status_code} across probed URLs ({tried}); "
            "confirm endpoint_url (for example http://localhost:11434/v1 or "
            "http://localhost:11434 for Ollama) or configure slot health_paths in "
            "catalogs/models.json."
        )
    return (
        f"Model slot {model_id!r} returned HTTP {status_code} at {last_url}; "
        "verify endpoint availability, path configuration, and external secret setup."
    )


def _unreachable_probe_result(
    model_id: str,
    probe_url: str,
    attempted_urls: Sequence[str],
    exc: Exception,
) -> dict[str, Any]:
    """Build a redacted reachability result when transport or credential lookup fails."""
    safe_err = _redact_raw_excerpt(str(exc))
    if isinstance(exc, PermissionError | KeyError):
        return {
            "model_id": model_id,
            "reachable": False,
            "url": probe_url,
            "status_code": None,
            "latency_ms": 0,
            "discovered_models": [],
            "attempted_urls": list(attempted_urls),
            "fallback_used": False,
            "failure_id": "secret_unavailable",
            "error": safe_err,
            "guidance": (
                f"Secret resolution unavailable for model slot {model_id!r}. "
                "Unlock the configured secret backend or configure secret:// credentials "
                "in catalogs/secrets.json."
            ),
        }
    return {
        "model_id": model_id,
        "reachable": False,
        "url": probe_url,
        "status_code": None,
        "latency_ms": 0,
        "discovered_models": [],
        "attempted_urls": list(attempted_urls),
        "fallback_used": False,
        "error": safe_err,
        "guidance": (
            f"Model slot {model_id!r} endpoint is offline or unreachable at {probe_url}. "
            "Start the local inference server or verify endpoint_url and secret:// setup."
        ),
    }


def _reachable_probe_result(
    model_id: str,
    probe_url: str,
    attempted_urls: Sequence[str],
    resp: HttpTransportResponse,
) -> dict[str, Any]:
    """Build a reachability result for a passing 2xx HTTP GET probe response."""
    fallback_used = len(attempted_urls) > 1
    suffix = " after subpath fallback." if fallback_used else "."
    return {
        "model_id": model_id,
        "reachable": True,
        "url": probe_url,
        "status_code": resp.status_code,
        "latency_ms": resp.latency_ms,
        "discovered_models": _extract_discovered_model_ids(resp.body),
        "discovered_model_metadata": _extract_discovered_model_metadata(resp.body),
        "attempted_urls": list(attempted_urls),
        "fallback_used": fallback_used,
        "error": None,
        "guidance": f"Model slot {model_id!r} responded cleanly at {probe_url}{suffix}",
    }


def _failed_status_probe_result(
    model_id: str,
    probe_url: str,
    attempted_urls: Sequence[str],
    resp: HttpTransportResponse,
) -> dict[str, Any]:
    """Build a redacted reachability result when probing finishes with a non-2xx HTTP status."""
    safe_body = _redact_raw_excerpt(resp.body)
    tried_note = (
        f" (attempted: {', '.join(attempted_urls)})"
        if len(attempted_urls) > 1 and resp.status_code in PROBE_FALLBACK_STATUS_CODES
        else ""
    )
    return {
        "model_id": model_id,
        "reachable": False,
        "url": probe_url,
        "status_code": resp.status_code,
        "latency_ms": resp.latency_ms,
        "discovered_models": [],
        "attempted_urls": list(attempted_urls),
        "fallback_used": False,
        "error": f"HTTP {resp.status_code}: {safe_body}{tried_note}",
        "guidance": _build_probe_failure_guidance(
            model_id,
            last_url=probe_url,
            status_code=resp.status_code,
            attempted_urls=attempted_urls,
            safe_body=safe_body,
        ),
    }


def _run_probe_candidates(  # noqa: PLR0913
    model_id: str,
    candidate_urls: Sequence[str],
    *,
    headers: Mapping[str, str],
    timeout_seconds: int,
    probe_fn: HttpProbeCallable,
    display_urls: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Probe ordered candidate URLs, falling back on 404/405 while halting on real errors."""
    shown_urls = (
        list(display_urls)
        if display_urls is not None and len(display_urls) == len(candidate_urls)
        else list(candidate_urls)
    )
    attempted_urls: list[str] = []
    last_resp: HttpTransportResponse | None = None
    last_url = shown_urls[0]
    for probe_url, shown_url in zip(candidate_urls, shown_urls, strict=True):
        attempted_urls.append(shown_url)
        last_url = shown_url
        try:
            resp = probe_fn(probe_url, headers, timeout_seconds)
        except (AdapterTransportError, KeyError, PermissionError, ValueError, OSError) as exc:
            return _unreachable_probe_result(model_id, shown_url, attempted_urls, exc)
        last_resp = resp
        if HTTP_OK_MIN <= resp.status_code <= HTTP_OK_MAX:
            return _reachable_probe_result(model_id, shown_url, attempted_urls, resp)
        if resp.status_code not in PROBE_FALLBACK_STATUS_CODES:
            break
    assert last_resp is not None
    return _failed_status_probe_result(model_id, last_url, attempted_urls, last_resp)
