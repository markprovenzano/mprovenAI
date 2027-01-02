"""HTTP chat execution and optional endpoint probes for one model check."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.contracts import ModelInvocationRequest, SecretResolver
from adapters.quota import run_governed_http
from adapters.transport import GenericCatalogModelAdapter, HttpProbeCallable, HttpTransportCallable
from adapters.transport_parts.constants import HTTP_PAYMENT_REQUIRED, HTTP_TOO_MANY_REQUESTS
from adapters.transport_parts.endpoint_vars import scrub_resolved_secrets
from adapters.transport_parts.parsing import _extract_reasoning_tokens, _strip_think_blocks
from adapters.transport_parts.status import extract_http_error_detail

from .namespace import live_model_check
from .reports import (
    _base_report,
    _finalize_error_report,
    _redact_model_text,
    _try_parse_json_object,
    _write_json_report,
)


def _decode_check_response(
    raw_body: str,
    *,
    expect_json: bool,
) -> tuple[str, dict[str, Any] | None, int, int, str | None]:
    """Extract redacted output text, optional parsed JSON, and token usage from HTTP JSON."""
    json_mod = live_model_check("json")
    try:
        envelope = json_mod.loads(raw_body)
    except json_mod.JSONDecodeError as exc:
        return "", None, 0, 0, f"model response body is invalid JSON: {exc}"
    if not isinstance(envelope, Mapping):
        return "", None, 0, 0, "model response envelope must be a JSON object"
    content, in_tokens, out_tokens = live_model_check("_extract_content_and_usage")(envelope)
    raw_str = (
        json_mod.dumps(content, sort_keys=True)
        if isinstance(content, Mapping | list)
        else str(content)
    )
    cleaned_str = _strip_think_blocks(raw_str) if "<think>" in raw_str.lower() else raw_str
    redacted_text = _redact_model_text(cleaned_str)
    parsed_json = _try_parse_json_object(redacted_text)
    if expect_json and parsed_json is None:
        return (
            redacted_text,
            None,
            in_tokens,
            out_tokens,
            "expected a JSON object in model output when expect_json=True",
        )
    return redacted_text, parsed_json, in_tokens, out_tokens, None


def _decode_thinking_tokens(raw_body: str) -> int:
    """Extract reported or estimated reasoning token count from a raw HTTP JSON response."""
    json_mod = live_model_check("json")
    try:
        envelope = json_mod.loads(raw_body)
    except json_mod.JSONDecodeError:
        return 0
    if not isinstance(envelope, Mapping):
        return 0
    content, _in_tok, _out_tok = live_model_check("_extract_content_and_usage")(envelope)
    return _extract_reasoning_tokens(envelope, content)


def _execute_http_check(
    adapter: GenericCatalogModelAdapter,
    request: ModelInvocationRequest,
    *,
    payload: Mapping[str, Any],
    secret_resolver: SecretResolver,
    http_transport: HttpTransportCallable | None,
) -> tuple[str, int, str | None, str | None, int | None, str | None]:
    """Send the OpenAI-compatible chat POST request and return body, latency, or error."""
    transport_fn = (
        live_model_check("urllib_http_transport") if http_transport is None else http_transport
    )
    resolved_url_secrets: tuple[Any, ...] = ()
    try:
        url, resolved_url_secrets = adapter.resolve_request_url(
            request, secret_resolver=secret_resolver
        )
        headers = adapter.build_request_headers(request, secret_resolver=secret_resolver)
        encoded = live_model_check("json").dumps(dict(payload), sort_keys=True).encode("utf-8")
        http_resp = run_governed_http(
            request,
            lambda: transport_fn(url, headers, encoded, request.timeout_seconds),
        )
    except live_model_check("AdapterTransportError") as exc:
        return (
            "",
            0,
            scrub_resolved_secrets(str(exc), resolved_url_secrets),
            scrub_resolved_secrets(exc.plain_english_guidance or str(exc), resolved_url_secrets),
            exc.status_code,
            exc.failure_id,
        )
    except (TimeoutError, ConnectionError, PermissionError, KeyError, OSError, ValueError) as exc:
        if isinstance(exc, TimeoutError):
            fid = "provider_timeout"
        elif isinstance(exc, PermissionError | KeyError):
            fid = "secret_unavailable"
        elif isinstance(exc, ConnectionError | OSError):
            fid = "endpoint_unreachable"
        else:
            fid = "model_unavailable"
        return (
            "",
            0,
            scrub_resolved_secrets(str(exc), resolved_url_secrets),
            (
                f"Model check failed for slot {request.model_id!r}. Verify endpoint_url, "
                "user_agent/default_headers, and external secret:// setup in catalogs/secrets.json."
            ),
            None,
            fid,
        )
    ok_min = live_model_check("HTTP_OK_MIN")
    ok_max = live_model_check("HTTP_OK_MAX")
    if not (ok_min <= http_resp.status_code <= ok_max):
        err = live_model_check("classify_http_status_error")(
            http_resp.status_code,
            model_id=request.model_id,
            safe_detail=scrub_resolved_secrets(
                extract_http_error_detail(http_resp.body), resolved_url_secrets
            ),
            response_headers=http_resp.quota_headers or http_resp.headers,
        )
        return (
            "",
            http_resp.latency_ms,
            scrub_resolved_secrets(str(err), resolved_url_secrets),
            scrub_resolved_secrets(err.plain_english_guidance, resolved_url_secrets),
            err.status_code,
            err.failure_id,
        )
    return http_resp.body, http_resp.latency_ms, None, None, None, None


def _check_synthetic_probe_block(
    slot: Mapping[str, Any],
    request: ModelInvocationRequest,
    *,
    role: str,
    is_probe: bool,
) -> tuple[str, str] | None:
    """Return ``(message, failure_id)`` when a synthetic chat probe targets a scarce-RPD slot."""
    if not (is_probe or role in {"probe", "health_probe", "watchlist_probe"}):
        return None
    from adapters.quota_engine.compat_bridge import shared_quota_engine  # noqa: PLC0415

    pdec = shared_quota_engine().check_admission(
        slot, upstream_model=request.effective_model_name, is_probe=True
    )
    if pdec.admitted:
        return None
    return (
        f"synthetic probe skipped for scarce-RPD slot {request.model_id!r}: {pdec.reason}",
        pdec.reason,
    )


def _run_optional_probe(  # noqa: PLR0913
    adapter: GenericCatalogModelAdapter,
    slot: Mapping[str, Any],
    *,
    role: str,
    secret_resolver: SecretResolver,
    environment: str,
    extra_headers: Mapping[str, str] | None,
    user_agent: str | None,
    probe_transport: HttpProbeCallable | None,
    probe_only: bool,
    output_path: Path | str | None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Run an opt-in GET probe and return ``(probe_result, early_return_report_or_none)``."""
    probe_result = adapter.probe_endpoint_reachability(
        slot,
        secret_resolver=secret_resolver,
        environment=environment,
        extra_headers=extra_headers,
        user_agent=user_agent,
        probe_transport=probe_transport,
    )
    if not probe_only and probe_result["reachable"]:
        return probe_result, None
    report = _base_report(slot, role=role, probe=probe_result, request_url=None)
    if not probe_result["reachable"]:
        probe_status = probe_result.get("status_code")
        if str(probe_result.get("failure_id") or "").strip() == "secret_unavailable":
            probe_fid = "secret_unavailable"
        elif probe_status == HTTP_TOO_MANY_REQUESTS:
            probe_fid = "rate_limit_exceeded"
        elif probe_status == HTTP_PAYMENT_REQUIRED:
            probe_fid = "billing_required"
        elif probe_status is None:
            probe_fid = "endpoint_unreachable"
        else:
            probe_fid = "model_unavailable"
        err_report = _finalize_error_report(
            report,
            message=str(probe_result.get("error") or "endpoint probe failed"),
            guidance=str(probe_result.get("guidance") or "Verify endpoint configuration."),
            failure_id=probe_fid,
            status_code=probe_status,
            output_path=output_path,
        )
        return probe_result, err_report
    report["guidance"] = str(probe_result.get("guidance", ""))
    report["saved_output_path"] = _write_json_report(report, output_path)
    return probe_result, report
