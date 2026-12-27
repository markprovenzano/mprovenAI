"""Map non-2xx HTTP statuses into structured transport errors with readable JSON details."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from adapters.contracts import REDACTED_SECRET_PLACEHOLDER, AdapterTransportError
from adapters.quota_parts.admission_policy import is_billing_exhaustion_error
from adapters.quota_parts.integration import latest_quota_observation
from mprovenAI.harness.runtime_policy import redact_sensitive_text

from .constants import (
    _SECRET_LIKE_RE,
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

DEFAULT_ERROR_DETAIL_MAX_CHARS = 240
_WAF_BLOCK_MARKERS: tuple[str, ...] = ("1010", "cloudflare", "user-agent")
_HTTP_PREFIX_RE = re.compile(r"^model transport returned HTTP \d{3}:\s*", re.IGNORECASE)
_PROVIDER_ORG_ID_RE = re.compile(r"\borg_[A-Za-z0-9]{16,}\b")


def _first_str_field(obj: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _detail_field_text(detail: Any) -> str:
    if isinstance(detail, str) and detail.strip():
        return detail.strip()
    if isinstance(detail, list) and detail:
        parts = [
            str(item.get("msg") or item.get("message") or "").strip()
            for item in detail
            if isinstance(item, Mapping)
        ]
        return "; ".join(p for p in parts if p)
    return ""


def _extract_from_mapping(obj: Mapping[str, Any]) -> str:
    err = obj.get("error")
    if isinstance(err, Mapping):
        if found := _first_str_field(err, ("message", "detail", "title")):
            return found
    elif isinstance(err, str) and err.strip():
        return err.strip()
    if found := _detail_field_text(obj.get("detail")):
        return found
    return _first_str_field(obj, ("message", "title"))


def _parse_json_error_message(raw_text: str) -> str:
    stripped = _HTTP_PREFIX_RE.sub("", raw_text.strip()).strip()
    if not stripped or stripped[0] not in "{[":
        return stripped
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return stripped
    if isinstance(parsed, Mapping):
        return _extract_from_mapping(parsed) or stripped
    if isinstance(parsed, list) and parsed and isinstance(parsed[0], Mapping):
        return _extract_from_mapping(parsed[0]) or stripped
    return stripped


def extract_http_error_detail(
    raw_body: str, *, max_chars: int = DEFAULT_ERROR_DETAIL_MAX_CHARS
) -> str:
    """Extract a readable provider error detail before redacting and bounding length."""
    extracted = _parse_json_error_message(str(raw_body or ""))
    collapsed = " ".join(extracted.split())
    if not collapsed:
        return ""
    redacted = _PROVIDER_ORG_ID_RE.sub("[REDACTED_ORG_ID]", collapsed)
    redacted = _SECRET_LIKE_RE.sub(REDACTED_SECRET_PLACEHOLDER, redacted)
    redacted = redact_sensitive_text(redacted, redact_pii=True)
    cap = max(32, int(max_chars))
    if len(redacted) <= cap:
        return redacted
    return f"{redacted[: cap - 3].rstrip()}..."


def _is_waf_or_user_agent_block(status_code: int, detail: str) -> bool:
    """Return True when an HTTP 403 body indicates a WAF or User-Agent signature block."""
    if status_code != HTTP_FORBIDDEN:
        return False
    lowered = detail.lower()
    return any(marker in lowered for marker in _WAF_BLOCK_MARKERS)


def _resolve_rate_limit_context(
    retry_after_seconds: int | None,
    quota_source: str | None,
) -> tuple[int | None, str | None]:
    """Fill missing 429 retry-after and quota-source diagnostics from the active exchange."""
    eff_retry = retry_after_seconds
    eff_source = (
        quota_source.strip() if isinstance(quota_source, str) and quota_source.strip() else None
    )
    if eff_retry is not None and eff_source is not None:
        return eff_retry, eff_source
    obs = latest_quota_observation()
    if not isinstance(obs, Mapping) or not obs.get("pressure"):
        return eff_retry, eff_source
    if eff_retry is None:
        raw_ra = obs.get("retry_after_seconds")
        if isinstance(raw_ra, int) and not isinstance(raw_ra, bool) and raw_ra >= 0:
            eff_retry = raw_ra
    if eff_source is None:
        raw_src = str(obs.get("quota_source") or "").strip()
        if raw_src:
            eff_source = raw_src
    return eff_retry, eff_source


def _format_rate_limit_detail(
    clean_detail: str,
    retry_after_seconds: int | None,
    quota_source: str | None,
) -> str:
    """Surface redacted 429 body detail together with retry-after and quota-source metadata."""
    meta: list[str] = []
    if retry_after_seconds is not None and "retry_after=" not in clean_detail:
        meta.append(f"retry_after={retry_after_seconds}s")
    if quota_source and "quota_source=" not in clean_detail:
        meta.append(f"quota_source={quota_source}")
    if clean_detail and meta:
        return f"{clean_detail} ({', '.join(meta)})"
    if clean_detail:
        return clean_detail
    if meta:
        return f"rate_limit_exceeded ({', '.join(meta)})"
    return "rate_limit_exceeded"


def _make_status_error(  # noqa: PLR0913
    status_code: int,
    *,
    failure_id: str,
    model_id: str,
    safe_detail: str,
    retryable: bool,
    guidance: str,
    retry_after_seconds: int | None = None,
    quota_source: str | None = None,
    response_headers: Mapping[str, str] | None = None,
) -> AdapterTransportError:
    clean_detail = extract_http_error_detail(safe_detail)
    detail_text = (
        _format_rate_limit_detail(clean_detail, retry_after_seconds, quota_source)
        if status_code == HTTP_TOO_MANY_REQUESTS and failure_id == "rate_limit_exceeded"
        else clean_detail
    )
    return AdapterTransportError(
        f"model transport returned HTTP {status_code}: {detail_text}",
        failure_id=failure_id,
        model_id=model_id,
        retryable=retryable,
        status_code=status_code,
        attempted_models=(model_id,) if model_id else (),
        plain_english_guidance=guidance,
        retry_after_seconds=retry_after_seconds,
        response_headers=response_headers,
    )


def _rate_limit_error(  # noqa: PLR0913
    status_code: int,
    *,
    model_id: str,
    safe_detail: str,
    retry_after_seconds: int | None,
    quota_source: str | None,
    response_headers: Mapping[str, str] | None = None,
) -> AdapterTransportError:
    if is_billing_exhaustion_error(
        extract_http_error_detail(safe_detail)
    ) or is_billing_exhaustion_error(safe_detail):
        return _make_status_error(
            status_code,
            failure_id="billing_required",
            model_id=model_id,
            safe_detail=safe_detail,
            retryable=False,
            guidance=(
                f"Model slot '{model_id}' reported insufficient balance or billing exhaustion "
                "(HTTP 429). Route traffic to active free-tier or local model slots while "
                "keeping healthy sibling models open."
            ),
            response_headers=response_headers,
        )
    eff_retry, eff_source = _resolve_rate_limit_context(retry_after_seconds, quota_source)
    meta_bits = [
        *([] if eff_retry is None else [f"retry_after={eff_retry}s"]),
        *([] if not eff_source else [f"quota_source={eff_source}"]),
    ]
    meta_note = f" [{', '.join(meta_bits)}]" if meta_bits else ""
    return _make_status_error(
        status_code,
        failure_id="rate_limit_exceeded",
        model_id=model_id,
        safe_detail=safe_detail,
        retryable=True,
        guidance=(
            f"Model slot '{model_id}' hit a rate or quota limit (HTTP 429){meta_note}. "
            "Allow catalog fallback to an alternate slot, wait for quota cooldown, "
            "or switch to a local model slot in catalogs/models.json."
        ),
        retry_after_seconds=eff_retry,
        quota_source=eff_source,
        response_headers=response_headers,
    )


def classify_http_status_error(  # noqa: PLR0913
    status_code: int,
    *,
    model_id: str,
    safe_detail: str,
    retry_after_seconds: int | None = None,
    quota_source: str | None = None,
    response_headers: Mapping[str, str] | None = None,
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
            response_headers=response_headers,
        )
    if status_code == HTTP_TOO_MANY_REQUESTS:
        return _rate_limit_error(
            status_code,
            model_id=model_id,
            safe_detail=safe_detail,
            retry_after_seconds=retry_after_seconds,
            quota_source=quota_source,
            response_headers=response_headers,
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
            response_headers=response_headers,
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
            response_headers=response_headers,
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
            response_headers=response_headers,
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
        response_headers=response_headers,
    )
