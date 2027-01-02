"""Stdlib urllib GET probe and JSON POST transport callables."""

from __future__ import annotations

import time
from collections.abc import Mapping

from adapters.contract_parts.http_headers import capture_live_rate_limit_headers
from adapters.contracts import AdapterTransportError

from .constants import DEFAULT_PROBE_TIMEOUT_SECONDS, HTTP_OK_MIN, HttpTransportResponse
from .namespace import live_transport
from .parsing import _redact_raw_excerpt


def _transport_response(
    status_code: int,
    body: str,
    headers: Mapping[str, str],
    latency_ms: int,
) -> HttpTransportResponse:
    """Build a transport response that keeps only catalog-matched quota headers."""
    return HttpTransportResponse(
        status_code=status_code,
        body=body,
        headers=headers,
        latency_ms=latency_ms,
        quota_headers=capture_live_rate_limit_headers(headers),
    )


def urllib_http_get_probe(
    url: str,
    headers: Mapping[str, str],
    timeout_seconds: int = DEFAULT_PROBE_TIMEOUT_SECONDS,
) -> HttpTransportResponse:
    """Execute a lightweight synchronous HTTP GET reachability probe using stdlib urllib."""
    urllib_error = live_transport("urllib_error")
    urllib_request = live_transport("urllib_request")
    if not live_transport("is_valid_http_endpoint")(url):
        raise ValueError(f"unsupported or invalid HTTP probe URL: {url!r}")
    prepared_headers = live_transport("merge_http_headers")(headers)
    req = urllib_request.Request(url, headers=prepared_headers, method="GET")
    started = time.monotonic()
    try:
        with urllib_request.urlopen(req, timeout=timeout_seconds) as resp:
            raw_body = resp.read().decode("utf-8", errors="replace")
            status = int(getattr(resp, "status", HTTP_OK_MIN))
            resp_headers = {str(k): str(v) for k, v in resp.headers.items()}
    except urllib_error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace") if exc.fp is not None else ""
        err_headers = (
            {str(k): str(v) for k, v in exc.headers.items()} if exc.headers is not None else {}
        )
        elapsed = max(0, int((time.monotonic() - started) * 1000))
        return _transport_response(int(exc.code), err_body, err_headers, elapsed)
    except TimeoutError as exc:
        raise AdapterTransportError(
            f"endpoint reachability probe timed out after {timeout_seconds}s: {url}",
            failure_id="provider_timeout",
            retryable=True,
        ) from exc
    except urllib_error.URLError as exc:
        is_timeout = isinstance(getattr(exc, "reason", None), TimeoutError)
        safe_reason = _redact_raw_excerpt(str(getattr(exc, "reason", exc)))
        raise AdapterTransportError(
            f"endpoint reachability probe unreachable ({safe_reason}): {url}",
            failure_id="provider_timeout" if is_timeout else "endpoint_unreachable",
            retryable=True,
        ) from exc
    elapsed = max(0, int((time.monotonic() - started) * 1000))
    return _transport_response(status, raw_body, resp_headers, elapsed)


def urllib_http_transport(
    url: str,
    headers: Mapping[str, str],
    body: bytes,
    timeout_seconds: int,
) -> HttpTransportResponse:
    """Execute a synchronous JSON HTTP POST request using the Python standard library."""
    urllib_error = live_transport("urllib_error")
    urllib_request = live_transport("urllib_request")
    if not live_transport("is_valid_http_endpoint")(url):
        raise ValueError(f"unsupported or invalid HTTP endpoint URL: {url!r}")
    prepared_headers = live_transport("merge_http_headers")(headers)
    req = urllib_request.Request(
        url,
        data=body,
        headers=prepared_headers,
        method="POST",
    )
    started = time.monotonic()
    try:
        with urllib_request.urlopen(req, timeout=timeout_seconds) as resp:
            raw_body = resp.read().decode("utf-8", errors="replace")
            status = int(getattr(resp, "status", HTTP_OK_MIN))
            resp_headers = {str(k): str(v) for k, v in resp.headers.items()}
    except urllib_error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace") if exc.fp is not None else ""
        err_headers = (
            {str(k): str(v) for k, v in exc.headers.items()} if exc.headers is not None else {}
        )
        elapsed = max(0, int((time.monotonic() - started) * 1000))
        return _transport_response(int(exc.code), err_body, err_headers, elapsed)
    except TimeoutError as exc:
        raise AdapterTransportError(
            f"model endpoint timed out after {timeout_seconds}s: {url}",
            failure_id="provider_timeout",
            retryable=True,
            plain_english_guidance=(
                "The selected inference endpoint timed out. Confirm the service is running "
                "or select an alternate slot in catalogs/models.json."
            ),
        ) from exc
    except urllib_error.URLError as exc:
        is_timeout = isinstance(getattr(exc, "reason", None), TimeoutError)
        safe_reason = _redact_raw_excerpt(str(getattr(exc, "reason", exc)))
        raise AdapterTransportError(
            f"model endpoint unreachable ({safe_reason}): {url}",
            failure_id="provider_timeout" if is_timeout else "endpoint_unreachable",
            retryable=True,
            plain_english_guidance=(
                "The configured inference endpoint appears offline or unreachable. "
                "Start the local model runtime or select another reachable slot in "
                "catalogs/models.json."
            ),
        ) from exc
    elapsed = max(0, int((time.monotonic() - started) * 1000))
    return _transport_response(status, raw_body, resp_headers, elapsed)
