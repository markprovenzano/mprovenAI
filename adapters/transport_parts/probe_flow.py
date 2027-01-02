"""Reachability probing and onboarding diagnostics for catalog model slots."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.contracts import AdapterTransportError, SecretResolver

from .constants import DEFAULT_PROBE_TIMEOUT_SECONDS, HttpProbeCallable
from .endpoint_vars import (
    propagate_secret_ref_override_backend,
    resolve_endpoint_url_template,
    scrub_resolved_secrets_in_payload,
)
from .headers import _clean_header_token
from .namespace import live_transport
from .probe_results import _run_probe_candidates, _unreachable_probe_result
from .urls import _append_unique, _build_candidate_probe_urls


def _apply_transport_overrides(
    model_entry: Mapping[str, Any],
    *,
    endpoint_url_override: str | None = None,
    upstream_model_override: str | None = None,
    secret_ref_override: str | None = None,
) -> dict[str, Any]:
    """Return a copy of ``model_entry`` with optional endpoint, upstream, and secret overrides."""
    effective = dict(model_entry)
    if isinstance(endpoint_url_override, str) and endpoint_url_override.strip():
        effective["endpoint_url"] = endpoint_url_override.strip()
    if isinstance(upstream_model_override, str) and upstream_model_override.strip():
        effective["upstream_model"] = upstream_model_override.strip()
    if isinstance(secret_ref_override, str) and secret_ref_override.strip():
        propagate_secret_ref_override_backend(effective, secret_ref_override)
        effective["secret_ref"] = secret_ref_override.strip()
    return effective


def _compose_onboarding_guidance(
    model_id: str,
    combined_issues: Sequence[str],
    endpoint_probe: Mapping[str, Any] | None,
) -> str:
    """Compose clear onboarding guidance preserving actionable endpoint-probe details."""
    if not combined_issues:
        return f"Model slot {model_id!r} passed transport and secret onboarding checks."
    base = (
        f"Complete onboarding prerequisites for model slot {model_id!r}: "
        f"{'; '.join(combined_issues)}."
    )
    if (
        isinstance(endpoint_probe, Mapping)
        and not endpoint_probe.get("reachable")
        and isinstance(endpoint_probe.get("guidance"), str)
        and endpoint_probe["guidance"].strip()
    ):
        return f"{base} {endpoint_probe['guidance'].strip()}"
    return base


def build_probe_headers(  # noqa: PLR0913
    adapter: Any,
    model_entry: Mapping[str, Any],
    *,
    secret_resolver: SecretResolver | None,
    environment: str,
    extra_headers: Mapping[str, str] | None = None,
    user_agent: str | None = None,
) -> dict[str, str]:
    """Build redacted-edge GET probe headers resolving ``secret://`` only when configured."""
    slot_headers = (
        model_entry.get("default_headers")
        if isinstance(model_entry.get("default_headers"), Mapping)
        else None
    )
    slot_ua = _clean_header_token(model_entry.get("user_agent"))
    slot_ua_layer = {"User-Agent": slot_ua} if slot_ua is not None else None
    headers = live_transport("merge_http_headers")(
        {"Accept": "application/json"},
        adapter._default_headers,
        slot_headers,
        slot_ua_layer,
        extra_headers,
        user_agent=user_agent,
        default_user_agent=adapter._default_user_agent,
    )
    raw_ref = model_entry.get("secret_ref")
    if not isinstance(raw_ref, str) or not raw_ref.strip():
        return headers
    if secret_resolver is None:
        raise PermissionError(f"secret_resolver required for secret_ref {raw_ref.strip()}")
    secret_val = secret_resolver.resolve(raw_ref.strip(), environment=environment)
    header_name = str(model_entry.get("auth_header") or adapter._default_auth_header).strip()
    raw_scheme = model_entry.get("auth_scheme")
    scheme = (
        str(raw_scheme).strip() if isinstance(raw_scheme, str) else adapter._default_auth_scheme
    )
    raw_token = secret_val.reveal()
    headers[header_name] = f"{scheme} {raw_token}" if scheme else raw_token
    return headers


def probe_endpoint_reachability(  # noqa: PLR0913
    adapter: Any,
    model_entry: Mapping[str, Any],
    *,
    secret_resolver: SecretResolver | None = None,
    environment: str = "local",
    endpoint_url_override: str | None = None,
    secret_ref_override: str | None = None,
    health_path: str | None = None,
    health_paths: Sequence[str] | None = None,
    extra_headers: Mapping[str, str] | None = None,
    user_agent: str | None = None,
    timeout_seconds: int = DEFAULT_PROBE_TIMEOUT_SECONDS,
    probe_transport: HttpProbeCallable | None = None,
) -> dict[str, Any]:
    """Execute an opt-in redacted HTTP GET reachability probe for a local or cloud slot."""
    effective_entry = _apply_transport_overrides(
        model_entry,
        endpoint_url_override=endpoint_url_override,
        secret_ref_override=secret_ref_override,
    )
    model_id = str(effective_entry.get("model_id", "")).strip() or "<missing_model_id>"
    endpoint = str(effective_entry.get("endpoint_url") or "").strip()
    if not live_transport("is_valid_http_endpoint")(endpoint):
        return {
            "model_id": model_id,
            "reachable": False,
            "url": None,
            "status_code": None,
            "latency_ms": 0,
            "discovered_models": [],
            "attempted_urls": [],
            "fallback_used": False,
            "error": ("valid http:// or https:// endpoint_url is required for reachability probe"),
            "guidance": (
                f"Supply an http(s) endpoint_url for model slot {model_id!r} via user "
                "configuration or catalogs/models.json ahead of live probing."
            ),
        }
    candidate_paths = live_transport("resolve_probe_paths")(
        effective_entry,
        health_path=health_path,
        health_paths=health_paths,
        default_health_paths=adapter._default_health_paths,
    )
    display_urls = _build_candidate_probe_urls(endpoint, candidate_paths)
    resolved_url_secrets: tuple[Any, ...] = ()
    try:
        expanded_endpoint, resolved_url_secrets = resolve_endpoint_url_template(
            endpoint,
            effective_entry.get("endpoint_secret_vars"),
            secret_resolver=secret_resolver,
            environment=environment,
        )
        runtime_urls = _build_candidate_probe_urls(expanded_endpoint, candidate_paths)
        headers = adapter._build_probe_headers(
            effective_entry,
            secret_resolver=secret_resolver,
            environment=environment,
            extra_headers=extra_headers,
            user_agent=user_agent,
        )
    except (AdapterTransportError, KeyError, PermissionError, ValueError, OSError) as exc:
        err_result = _unreachable_probe_result(model_id, display_urls[0], [], exc)
        return dict(scrub_resolved_secrets_in_payload(err_result, resolved_url_secrets))
    probe_fn = adapter._http_probe if probe_transport is None else probe_transport
    result = _run_probe_candidates(
        model_id,
        runtime_urls,
        display_urls=display_urls,
        headers=headers,
        timeout_seconds=max(1, int(timeout_seconds)),
        probe_fn=probe_fn,
    )
    return dict(scrub_resolved_secrets_in_payload(result, resolved_url_secrets))


def check_slot_onboarding_readiness(  # noqa: PLR0913
    adapter: Any,
    model_entry: Mapping[str, Any],
    *,
    secret_resolver: SecretResolver | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    environment: str = "local",
    probe_secret: bool = False,
    endpoint_url_override: str | None = None,
    upstream_model_override: str | None = None,
    secret_ref_override: str | None = None,
    probe_endpoint: bool = False,
    health_path: str | None = None,
    health_paths: Sequence[str] | None = None,
    extra_headers: Mapping[str, str] | None = None,
    user_agent: str | None = None,
    probe_transport: HttpProbeCallable | None = None,
) -> dict[str, Any]:
    """Return structured redacted onboarding diagnostics and setup guidance for one slot."""
    effective_entry = _apply_transport_overrides(
        model_entry,
        endpoint_url_override=endpoint_url_override,
        upstream_model_override=upstream_model_override,
        secret_ref_override=secret_ref_override,
    )

    model_id = str(effective_entry.get("model_id", "")).strip() or "<missing_model_id>"
    transport_issues = adapter.check_readiness(
        effective_entry,
        secret_resolver=secret_resolver,
        environment=environment,
    )
    raw_secret_ref = effective_entry.get("secret_ref")
    secret_ref = str(raw_secret_ref).strip() if isinstance(raw_secret_ref, str) else None
    secret_result = live_transport("validate_secret_ref_setup")(
        secret_ref,
        secrets_catalog=secrets_catalog,
        secret_resolver=secret_resolver,
        environment=environment,
        probe_resolve=probe_secret,
    )
    combined_issues = list(transport_issues)
    for err in secret_result.errors:
        _append_unique(combined_issues, err)
    endpoint_probe: Any = None
    if probe_endpoint and not combined_issues:
        endpoint_probe = adapter.probe_endpoint_reachability(
            effective_entry,
            secret_resolver=secret_resolver,
            environment=environment,
            health_path=health_path,
            health_paths=health_paths,
            extra_headers=extra_headers,
            user_agent=user_agent,
            probe_transport=probe_transport,
        )
        if not endpoint_probe["reachable"] and endpoint_probe["error"]:
            combined_issues.append(f"endpoint probe failed: {endpoint_probe['error']}")
    guidance = _compose_onboarding_guidance(model_id, combined_issues, endpoint_probe)
    return {
        "model_id": model_id,
        "ready": not combined_issues,
        "transport_issues": transport_issues,
        "secret_ready": secret_result.ready,
        "secret_resolved": secret_result.resolved,
        "endpoint_probe": endpoint_probe,
        "setup_steps": list(secret_result.setup_steps),
        "issues": combined_issues,
        "guidance": guidance,
    }
