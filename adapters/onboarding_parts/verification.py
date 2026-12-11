"""Redacted secret and model readiness checks plus the live execution handler."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from adapters.contracts import ModelInvocationResponse, SecretResolver
from adapters.transport import HttpProbeCallable, HttpTransportCallable

from .namespace import live_onboarding


def _extract_lookup_hints(
    secret_ref: str,
    adapter_id: str | None,
    secret_resolver: SecretResolver | None,
) -> tuple[str | None, str | None]:
    """Extract optional ``(expected_env_var, expected_lookup_hint)`` without revealing secrets."""
    if secret_resolver is None:
        return None, None
    get_fn = getattr(secret_resolver, "get_resolver", None)
    target = (
        get_fn(adapter_id)
        if callable(get_fn) and isinstance(adapter_id, str) and adapter_id
        else secret_resolver
    )
    if target is None:
        return None, None
    hints: tuple[str | None, str | None] = (None, None)
    try:
        env_fn = getattr(target, "expected_env_var", None)
        item_fn = getattr(target, "expected_item_name", None)
        kr_fn = getattr(target, "expected_service_and_account", None)
        if callable(env_fn):
            env_var = str(env_fn(secret_ref))
            hints = (env_var, f"env:{env_var}")
        elif callable(item_fn):
            hints = (None, f"bitwarden_item:{item_fn(secret_ref)}")
        elif callable(kr_fn):
            service, account = kr_fn(secret_ref)
            hints = (None, f"os_keyring:{service}/{account}")
    except ValueError:
        hints = (None, None)
    return hints


def verify_guided_secret_onboarding(  # noqa: PLR0913
    *,
    adapter_id: str,
    scope: str,
    key_name: str,
    secrets_catalog: Mapping[str, Any],
    secret_resolver: SecretResolver | None = None,
    environment: str = "local",
    probe_resolve: bool = False,
) -> dict[str, Any]:
    """Build and verify a logical ``secret://`` reference with redacted plain-English guidance."""
    try:
        secret_ref = live_onboarding("build_guided_secret_ref")(
            adapter_id,
            scope,
            key_name,
            secrets_catalog=secrets_catalog,
        )
    except ValueError:
        return {
            "ready": False,
            "resolved": False,
            "secret_ref": live_onboarding("REDACTED_SECRET_PLACEHOLDER"),
            "adapter_id": None,
            "environment": environment,
            "expected_env_var": None,
            "expected_lookup_hint": None,
            "setup_steps": [],
            "errors": [
                "invalid secret reference components; supply a cataloged adapter_id from "
                "catalogs/secrets.json with alphanumeric scope and key_name labels outside raw keys"
            ],
            "guidance": (
                "Choose a backend from catalogs/secrets.json and supply short logical names "
                "for scope and key_name while keeping raw credentials outside Git."
            ),
        }

    result = live_onboarding("validate_secret_ref_setup")(
        secret_ref,
        secrets_catalog=secrets_catalog,
        secret_resolver=secret_resolver,
        environment=environment,
        probe_resolve=probe_resolve,
    )
    env_var_hint, lookup_hint = _extract_lookup_hints(
        secret_ref,
        result.adapter_id,
        secret_resolver,
    )

    return {
        "ready": result.ready,
        "resolved": result.resolved,
        "secret_ref": result.secret_ref,
        "adapter_id": result.adapter_id,
        "environment": result.environment,
        "expected_env_var": env_var_hint,
        "expected_lookup_hint": lookup_hint,
        "setup_steps": list(result.setup_steps),
        "errors": list(result.errors),
        "guidance": result.guidance,
    }


def verify_guided_model_onboarding(  # noqa: PLR0913
    model_entry: Mapping[str, Any],
    *,
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    secrets_catalog: Mapping[str, Any],
    secret_resolver: SecretResolver | None = None,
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
    """Verify edge transport, external secret, and optional endpoint reachability readiness."""
    adapter = live_onboarding("GenericCatalogModelAdapter").for_catalog_models(
        models_catalog,
        http_probe=probe_transport,
    )
    return adapter.check_slot_onboarding_readiness(
        model_entry,
        secret_resolver=secret_resolver,
        secrets_catalog=secrets_catalog,
        environment=environment,
        probe_secret=probe_secret,
        endpoint_url_override=endpoint_url_override,
        upstream_model_override=upstream_model_override,
        secret_ref_override=secret_ref_override,
        probe_endpoint=probe_endpoint,
        health_path=health_path,
        health_paths=health_paths,
        extra_headers=extra_headers,
        user_agent=user_agent,
        probe_transport=probe_transport,
    )


def build_live_execution_handler(  # noqa: PLR0913
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    *,
    secrets_catalog: Mapping[str, Any] | None = None,
    secret_resolver: SecretResolver | None = None,
    default_candidate_model_ids: Sequence[str] = (),
    output_schema: Mapping[str, Any] | None = None,
    environment: str = "local",
    upstream_model_overrides: Mapping[str, str] | None = None,
    endpoint_url_overrides: Mapping[str, str] | None = None,
    secret_ref_overrides: Mapping[str, str] | None = None,
    system_instruction: str | None = None,
    http_transport: HttpTransportCallable | None = None,
    on_response: Callable[[ModelInvocationResponse], None] | None = None,
    on_attempt: Callable[[dict[str, Any]], None] | None = None,
    usage_update_policy: Mapping[str, Any] | None = None,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Compose a catalog-routed live/mockable ``StepHandler`` strictly at the adapter edge."""
    adapter = live_onboarding("GenericCatalogModelAdapter").for_catalog_models(
        models_catalog,
        http_transport=http_transport,
    )
    active_resolver: SecretResolver = (
        secret_resolver
        if secret_resolver is not None
        else live_onboarding("build_default_secret_resolver_registry")(
            secrets_catalog=secrets_catalog
        )
    )
    return live_onboarding("build_routed_step_handler")(
        models_catalog,
        adapter,
        default_candidate_model_ids=default_candidate_model_ids,
        secret_resolver=active_resolver,
        output_schema=output_schema,
        environment=environment,
        upstream_model_overrides=upstream_model_overrides,
        endpoint_url_overrides=endpoint_url_overrides,
        secret_ref_overrides=secret_ref_overrides,
        system_instruction=system_instruction,
        on_response=on_response,
        on_attempt=on_attempt,
        usage_update_policy=usage_update_policy,
    )
