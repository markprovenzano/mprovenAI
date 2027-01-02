"""Single-slot model-check execution over cataloged endpoints."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.contract_parts.lineage import match_local_model_tag
from adapters.contracts import SecretResolver
from adapters.onboarding_parts.discovery import discover_local_runtime_models
from adapters.quota import attach_quota_status, record_exchange_tokens
from adapters.transport import HttpProbeCallable, HttpTransportCallable

from .fault_attribution import (
    ATTRIBUTION_STATUS_CODES,
    DEFAULT_PROBE_BUDGET,
    attribute_http_fault,
)
from .http_flow import (
    _check_synthetic_probe_block,
    _decode_check_response,
    _decode_thinking_tokens,
    _execute_http_check,
    _run_optional_probe,
)
from .namespace import live_model_check
from .prompt_assembly import resolve_role_system_text
from .reports import (
    _base_report,
    _build_check_payload,
    _compose_user_message,
    _estimate_cost,
    _finalize_error_report,
    _load_json_catalog,
    _write_json_report,
)


def resolve_check_dependencies(
    models_catalog: Any,
    secrets_catalog: Mapping[str, Any] | None,
    secret_resolver: SecretResolver | None,
    *,
    load_json_catalog_fn: Any = _load_json_catalog,
) -> tuple[Any, Mapping[str, Any], SecretResolver]:
    """Load default catalogs read-only and initialize the default secret resolver registry."""
    loaded_models = (
        models_catalog
        if models_catalog is not None
        else load_json_catalog_fn(live_model_check("DEFAULT_MODELS_CATALOG_PATH"))
    )
    loaded_secrets = (
        secrets_catalog
        if secrets_catalog is not None
        else load_json_catalog_fn(live_model_check("DEFAULT_SECRETS_CATALOG_PATH"))
    )
    active_resolver: SecretResolver = (
        secret_resolver
        if secret_resolver is not None
        else live_model_check("build_default_secret_resolver_registry")(
            secrets_catalog=loaded_secrets
        )
    )
    return loaded_models, loaded_secrets, active_resolver


def _resolve_check_dependencies(
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    secrets_catalog: Mapping[str, Any] | None,
    secret_resolver: SecretResolver | None,
) -> tuple[Mapping[str, Any] | Sequence[Mapping[str, Any]], Mapping[str, Any], SecretResolver]:
    return resolve_check_dependencies(
        models_catalog, secrets_catalog, secret_resolver, load_json_catalog_fn=_load_json_catalog
    )


def _resolve_system_text(role: str, system_instruction: str | None) -> str:
    return resolve_role_system_text(role, system_instruction)


def _apply_local_discovery(
    slot: dict[str, Any],
    *,
    endpoint_url_override: str | None,
    upstream_model_override: str | None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    probe_transport: HttpProbeCallable | None,
) -> None:
    """Align a local slot's endpoint and model with ``discover_local_runtime_models``."""
    if str(slot.get("privacy_tier") or "").strip() != "local_only":
        return
    slot_id = str(slot.get("model_id") or "").strip()
    overrides = {slot_id: endpoint_url_override} if endpoint_url_override else None
    disc = discover_local_runtime_models(
        [slot],
        onboarding_profiles=onboarding_profiles,
        endpoint_url_overrides=overrides,
        probe_transport=probe_transport,
    )
    resolved_ep = (disc.get("resolved_local_endpoints") or {}).get(slot_id)
    if resolved_ep and not endpoint_url_override:
        slot["endpoint_url"] = resolved_ep
    resolved_mod = (disc.get("resolved_local_models") or {}).get(slot_id)
    if resolved_mod and not upstream_model_override:
        slot["upstream_model"] = resolved_mod


def _finalize_http_error(  # noqa: PLR0913
    report: dict[str, Any],
    *,
    err_msg: str,
    err_guidance: str | None,
    err_fid: str | None,
    status_code: int | None,
    enable_fault_attribution: bool,
    probe_ctx: Mapping[str, Any],
    output_path: Path | str | None,
) -> dict[str, Any]:
    """Attach optional 400/404/422 fault-attribution probe results and finalize error report."""
    fault_attr: dict[str, Any] | None = None
    eff_fid = err_fid or "model_unavailable"
    eff_guidance = err_guidance or err_msg
    if enable_fault_attribution and status_code in ATTRIBUTION_STATUS_CODES:
        fault_attr = attribute_http_fault(
            status_code=status_code,
            raw_error_detail=err_msg,
            slot=probe_ctx["slot"],
            request=probe_ctx["request"],
            adapter=probe_ctx["adapter"],
            secret_resolver=probe_ctx["secret_resolver"],
            http_transport=probe_ctx["http_transport"],
            models_catalog=probe_ctx["models_catalog"],
            usage_snapshot=probe_ctx["usage_snapshot"],
            routing_feedback=probe_ctx["routing_feedback"],
            quota_state=probe_ctx["quota_state"],
            budget_tracker=probe_ctx["budget_tracker"],
            probe_budget=probe_ctx["probe_budget"],
        )
        eff_fid = str(fault_attr.get("failure_id") or eff_fid)
        eff_guidance = str(fault_attr.get("guidance") or eff_guidance)
    return _finalize_error_report(
        report,
        message=err_msg,
        guidance=eff_guidance,
        failure_id=eff_fid,
        status_code=status_code,
        fault_class=(
            str(fault_attr.get("fault_class")) if isinstance(fault_attr, Mapping) else None
        ),
        fault_attribution=fault_attr,
        output_path=output_path,
    )


def _sync_local_discovered_tag(slot: dict[str, Any], probe_result: Any) -> None:
    if (
        isinstance(probe_result, Mapping)
        and str(slot.get("privacy_tier") or "").strip() == "local_only"
        and (
            matched := match_local_model_tag(
                slot.get("upstream_model"), probe_result.get("discovered_models")
            )
        )
    ):
        slot["upstream_model"] = matched


def _slot_profile_kwargs(
    params: Mapping[str, Any], max_tok: int | None, timeout_s: int | None
) -> dict[str, Any]:
    kw: dict[str, Any] = dict(params)
    opts = (("max_output_tokens_override", max_tok), ("timeout_seconds_override", timeout_s))
    kw.update({k: v for k, v in opts if v is not None})
    return kw


def run_model_check(  # noqa: PLR0913
    slot_id: str,
    prompt: str,
    input_text: str = "",
    *,
    role: str = "drafter",
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    model_capabilities: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    secret_resolver: SecretResolver | None = None,
    endpoint_url_override: str | None = None,
    upstream_model_override: str | None = None,
    secret_ref_override: str | None = None,
    max_output_tokens_override: int | None = None,
    timeout_seconds_override: int | None = None,
    extra_headers: Mapping[str, str] | None = None,
    user_agent: str | None = None,
    system_instruction: str | None = None,
    expect_json: bool = False,
    probe_first: bool = False,
    probe_only: bool = False,
    is_probe: bool = False,
    output_path: Path | str | None = None,
    http_transport: HttpTransportCallable | None = None,
    probe_transport: HttpProbeCallable | None = None,
    environment: str = "local",
    enable_fault_attribution: bool = True,
    quota_state: Mapping[str, Any] | None = None,
    usage_snapshot: Mapping[str, Any] | None = None,
    routing_feedback: Mapping[str, Any] | None = None,
    budget_tracker: Any = None,
    probe_budget: int = DEFAULT_PROBE_BUDGET,
) -> dict[str, Any]:
    """Send a prompt + input text to one cataloged model slot and return a redacted report."""
    loaded_models, _loaded_secrets, active_resolver = _resolve_check_dependencies(
        models_catalog, secrets_catalog, secret_resolver
    )
    slot_kw = _slot_profile_kwargs(
        {
            "endpoint_url_override": endpoint_url_override,
            "upstream_model_override": upstream_model_override,
            "secret_ref_override": secret_ref_override,
            "extra_headers": extra_headers,
            "user_agent": user_agent,
            "model_capabilities": model_capabilities,
            "onboarding_profiles": onboarding_profiles,
        },
        max_output_tokens_override,
        timeout_seconds_override,
    )
    slot = live_model_check("resolve_model_slot_profile")(loaded_models, slot_id, **slot_kw)
    adapter = live_model_check("GenericCatalogModelAdapter").for_catalog_models(
        loaded_models,
        http_transport=http_transport,
        http_probe=probe_transport,
    )

    probe_result: dict[str, Any] | None = None
    if probe_first or probe_only:
        _apply_local_discovery(
            slot,
            endpoint_url_override=endpoint_url_override,
            upstream_model_override=upstream_model_override,
            onboarding_profiles=onboarding_profiles,
            probe_transport=probe_transport,
        )
        probe_result, early_report = _run_optional_probe(
            adapter,
            slot,
            role=role,
            secret_resolver=active_resolver,
            environment=environment,
            extra_headers=extra_headers,
            user_agent=user_agent,
            probe_transport=probe_transport,
            probe_only=probe_only,
            output_path=output_path,
        )
        if early_report is not None:
            return early_report
        _sync_local_discovered_tag(slot, probe_result)

    user_message = _compose_user_message(prompt, input_text)
    if not user_message:
        report = _base_report(slot, role=role, probe=probe_result, request_url=None)
        return _finalize_error_report(
            report,
            message="prompt or input_text is required for model check execution",
            guidance="Provide --prompt or --input-text when invoking a model slot.",
            failure_id="invalid_input",
            output_path=output_path,
        )

    system_text = _resolve_system_text(role, system_instruction)
    try:
        request = live_model_check("build_model_request_from_catalog")(
            slot,
            {"role": role, "prompt": prompt},
            environment=environment,
            system_instruction=system_text,
            extra_headers=extra_headers,
        )
        request_url = adapter.build_request_url(request)
    except (ValueError, PermissionError) as exc:
        report = _base_report(slot, role=role, probe=probe_result, request_url=None)
        return _finalize_error_report(
            report,
            message=str(exc),
            guidance="Verify endpoint_url, secret_ref, and catalog slot configuration.",
            failure_id="secret_unavailable"
            if isinstance(exc, PermissionError)
            else "model_unavailable",
            output_path=output_path,
        )

    report = _base_report(slot, role=role, probe=probe_result, request_url=request_url)
    payload = _build_check_payload(
        request,
        system_text=system_text,
        user_message=user_message,
        expect_json=expect_json,
    )
    err_msg: str | None
    err_guidance: str | None
    err_fid: str | None
    if blocked := _check_synthetic_probe_block(slot, request, role=role, is_probe=is_probe):
        err_guidance = "Zero-token GET probes or non-scarce slots preserve daily quota."
        raw_body, latency_ms, err_msg, status_code, err_fid = "", 0, blocked[0], None, blocked[1]
    else:
        raw_body, latency_ms, err_msg, err_guidance, status_code, err_fid = _execute_http_check(
            adapter,
            request,
            payload=payload,
            secret_resolver=active_resolver,
            http_transport=http_transport,
        )
    report["latency_ms"] = latency_ms
    if err_msg is not None:
        return _finalize_http_error(
            report,
            err_msg=err_msg,
            err_guidance=err_guidance,
            err_fid=err_fid,
            status_code=status_code,
            enable_fault_attribution=enable_fault_attribution,
            probe_ctx={
                "slot": slot,
                "request": request,
                "adapter": adapter,
                "secret_resolver": active_resolver,
                "http_transport": http_transport,
                "models_catalog": loaded_models,
                "usage_snapshot": usage_snapshot,
                "routing_feedback": routing_feedback,
                "quota_state": quota_state,
                "budget_tracker": budget_tracker,
                "probe_budget": probe_budget,
            },
            output_path=output_path,
        )

    output_text, parsed_json, in_tokens, out_tokens, parse_err = _decode_check_response(
        raw_body,
        expect_json=expect_json,
    )
    report["output_text"] = output_text
    report["parsed_json"] = parsed_json
    report["input_tokens"] = in_tokens
    report["output_tokens"] = out_tokens
    report["thinking_tokens"] = _decode_thinking_tokens(raw_body)
    report["estimated_cost_usd"] = _estimate_cost(request, in_tokens, out_tokens)
    record_exchange_tokens(request, in_tokens + out_tokens)
    attach_quota_status(report)
    if parse_err is not None:
        return _finalize_error_report(
            report,
            message=parse_err,
            guidance="Review output_text or run without --expect-json for free-form inspection.",
            failure_id="invalid_response",
            output_path=output_path,
        )

    report["guidance"] = (
        f"Role {role!r} completed cleanly on slot {slot_id!r} "
        f"({request.effective_model_name}) in {latency_ms}ms."
    )
    report["saved_output_path"] = _write_json_report(report, output_path)
    return report


__all__ = ["resolve_check_dependencies", "run_model_check"]
