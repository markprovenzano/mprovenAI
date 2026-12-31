"""Catalog-driven HTTP invocation for ``GenericCatalogModelAdapter``."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import Any

from adapters.contracts import (
    AdapterTransportError,
    ModelInvocationRequest,
    ModelInvocationResponse,
    SecretResolver,
)
from adapters.quota import latest_quota_observation, record_exchange_tokens, run_governed_http
from adapters.quota_engine.compat_bridge import clamp_outbound_max_tokens

from .constants import HTTP_OK_MAX, HTTP_OK_MIN
from .endpoint_vars import resolve_endpoint_url_template, scrub_resolved_secrets
from .namespace import live_transport
from .parsing import (
    _estimate_response_cost,
    _extract_content_and_usage,
    _parse_delta_payload,
    _parse_retry_after_seconds,
    _redact_raw_excerpt,
)
from .status import extract_http_error_detail


def build_request_payload(adapter: Any, request: ModelInvocationRequest) -> dict[str, Any]:
    """Construct a provider-agnostic JSON completion body with dynamic token-ceiling clamping."""
    system_text = request.system_instruction or adapter._default_system_instruction
    est_input_tokens = math.ceil((len(system_text) + len(request.projected_prompt)) / 3)
    effective_max_tokens = clamp_outbound_max_tokens(
        request, estimated_input_tokens=est_input_tokens
    )
    payload: dict[str, Any] = {
        "model": request.effective_model_name,
        "messages": [
            {"role": "system", "content": system_text},
            {"role": "user", "content": request.projected_prompt},
        ],
        "temperature": request.temperature,
        "top_p": request.top_p,
        "max_tokens": effective_max_tokens,
    }
    if request.top_k is not None:
        payload["top_k"] = request.top_k
    if request.stop_sequences:
        payload["stop"] = list(request.stop_sequences)
    if isinstance(request.output_schema, Mapping):
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": "step_decision",
                "strict": True,
                "schema": dict(request.output_schema),
            },
        }
    else:
        payload["response_format"] = {"type": "json_object"}
    return payload


def build_request_headers(
    adapter: Any,
    request: ModelInvocationRequest,
    *,
    secret_resolver: SecretResolver | None = None,
) -> dict[str, str]:
    """Build outbound HTTP headers resolving ``secret://`` strictly at the transport edge."""
    headers = live_transport("merge_http_headers")(
        {"Content-Type": "application/json", "Accept": "application/json"},
        adapter._default_headers,
        request.extra_headers,
        default_user_agent=adapter._default_user_agent,
    )

    if request.secret_ref is not None:
        readiness_errors = adapter._check_secret_readiness(
            request.secret_ref,
            secret_resolver,
            request.environment,
        )
        if readiness_errors or secret_resolver is None:
            raise PermissionError("; ".join(readiness_errors or ["missing secret_resolver"]))
        secret_value = secret_resolver.resolve(
            request.secret_ref,
            environment=request.environment,
        )
        header_name = request.auth_header or adapter._default_auth_header
        scheme = (
            request.auth_scheme if request.auth_scheme is not None else adapter._default_auth_scheme
        )
        raw_token = secret_value.reveal()
        headers[header_name] = f"{scheme} {raw_token}" if scheme else raw_token
    return headers


def parse_response_body(raw_body: str) -> tuple[dict[str, Any], int, int, str]:
    """Decode an HTTP response body into ``(delta, input_tokens, output_tokens, excerpt)``."""
    try:
        envelope = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise ValueError(f"transport response body is invalid JSON: {exc}") from exc
    if not isinstance(envelope, Mapping):
        raise ValueError("transport response JSON must be an object")
    content, in_tokens, out_tokens = _extract_content_and_usage(envelope)
    delta = _parse_delta_payload(content)
    excerpt = _redact_raw_excerpt(str(content))
    return delta, in_tokens, out_tokens, excerpt


def _resolve_invoke_url(
    adapter: Any,
    request: ModelInvocationRequest,
    secret_resolver: SecretResolver | None,
) -> tuple[str, tuple[Any, ...]]:
    resolve_fn = getattr(adapter, "resolve_request_url", None)
    if callable(resolve_fn):
        resolved = resolve_fn(request, secret_resolver=secret_resolver)
        return str(resolved[0]), tuple(resolved[1])
    return resolve_endpoint_url_template(
        adapter.build_request_url(request),
        request.endpoint_secret_vars,
        secret_resolver=secret_resolver,
        environment=request.environment,
    )


def _collect_request_scrub_secrets(
    adapter: Any,
    request: ModelInvocationRequest,
    headers: Mapping[str, str],
    resolved_url_secrets: tuple[Any, ...],
) -> list[Any]:
    scrub_secrets: list[Any] = list(resolved_url_secrets)
    if request.secret_ref is None:
        return scrub_secrets
    auth_hdr = str(request.auth_header or getattr(adapter, "_default_auth_header", "Authorization"))
    raw_hdr = str(headers.get(auth_hdr) or "").strip()
    if not raw_hdr:
        return scrub_secrets
    scheme = (
        request.auth_scheme
        if request.auth_scheme is not None
        else str(getattr(adapter, "_default_auth_scheme", "Bearer"))
    )
    tok = raw_hdr[len(scheme) :].strip() if scheme and raw_hdr.startswith(scheme) else raw_hdr
    if tok:
        scrub_secrets.append(tok)
    return scrub_secrets


def invoke(
    adapter: Any,
    request: ModelInvocationRequest,
    *,
    secret_resolver: SecretResolver | None = None,
) -> ModelInvocationResponse:
    """Execute one stateless catalog-driven HTTP model invocation."""
    if request.adapter_type and request.adapter_type not in adapter._supported_adapter_types:
        raise ValueError(
            f"request adapter_type {request.adapter_type!r} outside supported "
            f"{sorted(adapter._supported_adapter_types)}"
        )
    url, resolved_url_secrets = _resolve_invoke_url(adapter, request, secret_resolver)
    headers = adapter.build_request_headers(request, secret_resolver=secret_resolver)
    scrub_secrets = _collect_request_scrub_secrets(adapter, request, headers, resolved_url_secrets)
    payload = adapter.build_request_payload(request)
    encoded = json.dumps(payload, sort_keys=True).encode("utf-8")

    try:
        http_resp = run_governed_http(
            request,
            lambda: adapter._http_transport(url, headers, encoded, request.timeout_seconds),
        )
    except AdapterTransportError as exc:
        observation = exc.quota_observation or latest_quota_observation()
        clean_msg = scrub_resolved_secrets(str(exc), scrub_secrets)
        clean_guidance = scrub_resolved_secrets(exc.plain_english_guidance, scrub_secrets)
        if exc.model_id and clean_msg == str(exc) and clean_guidance == exc.plain_english_guidance:
            exc.quota_observation = observation
            raise
        raise AdapterTransportError(
            clean_msg,
            failure_id=exc.failure_id,
            model_id=exc.model_id or request.model_id,
            retryable=exc.retryable,
            status_code=exc.status_code,
            attempted_models=exc.attempted_models or (request.model_id,),
            plain_english_guidance=clean_guidance,
            retry_after_seconds=exc.retry_after_seconds,
            quota_observation=observation,
            response_headers=exc.response_headers,
        ) from exc
    except TimeoutError as exc:
        raise AdapterTransportError(
            f"model slot {request.model_id!r} timed out after {request.timeout_seconds}s",
            failure_id="provider_timeout",
            model_id=request.model_id,
            retryable=True,
            attempted_models=(request.model_id,),
            plain_english_guidance=(
                f"Model slot '{request.model_id}' timed out. Verify endpoint availability "
                "or switch to another selectable slot in catalogs/models.json."
            ),
            quota_observation=latest_quota_observation(),
        ) from exc
    except (ConnectionError, OSError) as exc:
        safe_detail = scrub_resolved_secrets(_redact_raw_excerpt(str(exc)), scrub_secrets)
        raise AdapterTransportError(
            f"model slot {request.model_id!r} unreachable: {safe_detail}",
            failure_id="endpoint_unreachable",
            model_id=request.model_id,
            retryable=True,
            attempted_models=(request.model_id,),
            plain_english_guidance=(
                f"Model slot '{request.model_id}' is offline or unreachable. "
                "Start the configured local runtime or use a fallback slot in "
                "catalogs/models.json."
            ),
            quota_observation=latest_quota_observation(),
        ) from exc
    if not (HTTP_OK_MIN <= http_resp.status_code <= HTTP_OK_MAX):
        safe_detail = scrub_resolved_secrets(
            extract_http_error_detail(http_resp.body), scrub_secrets
        )
        obs = latest_quota_observation()
        retry_after = _parse_retry_after_seconds(http_resp.headers)
        if retry_after is None and isinstance(obs, Mapping):
            raw_ra = obs.get("retry_after_seconds")
            if isinstance(raw_ra, int) and not isinstance(raw_ra, bool) and raw_ra >= 0:
                retry_after = raw_ra
        quota_source = (
            str(obs.get("quota_source") or "").strip() or None if isinstance(obs, Mapping) else None
        )
        error = live_transport("classify_http_status_error")(
            http_resp.status_code,
            model_id=request.model_id,
            safe_detail=safe_detail,
            retry_after_seconds=retry_after,
            quota_source=quota_source,
            response_headers=http_resp.quota_headers or http_resp.headers,
        )
        error.quota_observation = obs
        raise error

    delta, in_tokens, out_tokens, excerpt = adapter.parse_response_body(http_resp.body)
    record_exchange_tokens(request, in_tokens + out_tokens, completion_tokens=out_tokens)
    return ModelInvocationResponse(
        model_id=request.model_id,
        delta=delta,
        input_tokens=in_tokens,
        output_tokens=out_tokens,
        latency_ms=http_resp.latency_ms,
        estimated_cost_usd=_estimate_response_cost(request, in_tokens, out_tokens),
        raw_text_redacted=scrub_resolved_secrets(excerpt, scrub_secrets),
        quota_observation=latest_quota_observation(),
    )
