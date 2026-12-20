"""Map non-2xx HTTP statuses into structured transport errors."""

from __future__ import annotations

from adapters.contracts import AdapterTransportError

from .constants import (
    HTTP_FORBIDDEN,
    HTTP_GATEWAY_TIMEOUT,
    HTTP_GONE,
    HTTP_NOT_FOUND,
    HTTP_PAYMENT_REQUIRED,
    HTTP_SERVER_ERROR_MIN,
    HTTP_TIMEOUT,
    HTTP_TOO_MANY_REQUESTS,
    HTTP_UNAUTHORIZED,
)

_WAF_BLOCK_MARKERS: tuple[str, ...] = ("1010", "cloudflare", "user-agent")


def _is_waf_or_user_agent_block(status_code: int, detail: str) -> bool:
    """Return True when an HTTP 403 body indicates a WAF or User-Agent signature block."""
    if status_code != HTTP_FORBIDDEN:
        return False
    lowered = detail.lower()
    return any(marker in lowered for marker in _WAF_BLOCK_MARKERS)


def _make_status_error(  # noqa: PLR0913
    status_code: int,
    *,
    failure_id: str,
    model_id: str,
    safe_detail: str,
    retryable: bool,
    guidance: str,
    retry_after_seconds: int | None = None,
) -> AdapterTransportError:
    return AdapterTransportError(
        f"model transport returned HTTP {status_code}: {safe_detail}",
        failure_id=failure_id,
        model_id=model_id,
        retryable=retryable,
        status_code=status_code,
        attempted_models=(model_id,) if model_id else (),
        plain_english_guidance=guidance,
        retry_after_seconds=retry_after_seconds,
    )


def classify_http_status_error(
    status_code: int,
    *,
    model_id: str,
    safe_detail: str,
    retry_after_seconds: int | None = None,
) -> AdapterTransportError:
    """Map a non-2xx HTTP status into a structured, redacted ``AdapterTransportError``."""
    if status_code == HTTP_PAYMENT_REQUIRED:
        return _make_status_error(
            status_code,
            failure_id="billing_required",
            model_id=model_id,
            safe_detail=safe_detail,
            retryable=False,
            guidance=(
                f"Model slot '{model_id}' requires paid billing or credits (HTTP 402). "
                "Set status='paused' in catalogs/models/ or route traffic to an active "
                "free-tier or local model slot."
            ),
        )
    if status_code == HTTP_TOO_MANY_REQUESTS:
        return _make_status_error(
            status_code,
            failure_id="rate_limit_exceeded",
            model_id=model_id,
            safe_detail=safe_detail,
            retryable=True,
            guidance=(
                f"Model slot '{model_id}' hit a rate or quota limit (HTTP 429). "
                "Allow catalog fallback to an alternate slot, wait for quota cooldown, "
                "or switch to a local model slot in catalogs/models.json."
            ),
            retry_after_seconds=retry_after_seconds,
        )
    if status_code in {HTTP_TIMEOUT, HTTP_GATEWAY_TIMEOUT}:
        return _make_status_error(
            status_code,
            failure_id="provider_timeout",
            model_id=model_id,
            safe_detail=safe_detail,
            retryable=True,
            guidance=(
                f"Model slot '{model_id}' timed out (HTTP {status_code}). "
                "Verify the inference endpoint is responsive, try a fallback slot, or "
                "increase timeout_seconds in catalogs/models.json."
            ),
            retry_after_seconds=retry_after_seconds,
        )
    if status_code in {HTTP_UNAUTHORIZED, HTTP_FORBIDDEN}:
        guidance = (
            f"Upstream gateway blocked model slot '{model_id}' (HTTP 403, possible WAF or "
            "User-Agent check such as Cloudflare Error 1010). Configure user_agent or "
            "default_headers in catalogs/models.json or adapter headers, and verify the "
            "selected secret:// credentials in catalogs/secrets.json."
            if _is_waf_or_user_agent_block(status_code, safe_detail)
            else (
                f"Authentication failed for model slot '{model_id}' (HTTP {status_code}). "
                "Verify the selected secret:// reference and backend in catalogs/secrets.json, "
                "or switch to a local slot requiring zero external credentials."
            )
        )
        return _make_status_error(
            status_code,
            failure_id="model_unavailable",
            model_id=model_id,
            safe_detail=safe_detail,
            retryable=False,
            guidance=guidance,
        )
    if status_code in {HTTP_NOT_FOUND, HTTP_GONE}:
        return _make_status_error(
            status_code,
            failure_id="model_unavailable",
            model_id=model_id,
            safe_detail=safe_detail,
            retryable=False,
            guidance=(
                f"Model slot '{model_id}' reported a missing or retired upstream model "
                f"(HTTP {status_code}). Move dead slots to catalogs/models_retired.json "
                "or route traffic to an active healthy slot."
            ),
        )
    is_server_err = status_code >= HTTP_SERVER_ERROR_MIN
    return _make_status_error(
        status_code,
        failure_id="model_unavailable",
        model_id=model_id,
        safe_detail=safe_detail,
        retryable=is_server_err,
        guidance=(
            f"Model slot '{model_id}' returned HTTP {status_code} and could not complete "
            "the request. Confirm endpoint_url and upstream_model in catalogs/models.json "
            "or route through an available fallback slot."
        ),
        retry_after_seconds=retry_after_seconds if is_server_err else None,
    )
