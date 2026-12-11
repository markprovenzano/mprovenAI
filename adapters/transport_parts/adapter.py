"""Catalog-driven HTTP ``ModelAdapter`` with zero hardcoded model or routing choices."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from adapters.contracts import ModelInvocationRequest, ModelInvocationResponse, SecretResolver

from .constants import (
    DEFAULT_API_PATH,
    DEFAULT_AUTH_HEADER,
    DEFAULT_AUTH_SCHEME,
    DEFAULT_HEALTH_PATH,
    DEFAULT_HEALTH_PATHS,
    DEFAULT_PROBE_TIMEOUT_SECONDS,
    DEFAULT_SYSTEM_INSTRUCTION,
    DEFAULT_USER_AGENT,
    OPENAI_COMPATIBLE_ADAPTER_TYPES,
    HttpProbeCallable,
    HttpTransportCallable,
)
from .headers import _clean_header_token, _normalize_default_headers
from .invoke_flow import build_request_headers as _build_request_headers
from .invoke_flow import build_request_payload as _build_request_payload
from .invoke_flow import invoke as _invoke
from .invoke_flow import parse_response_body as _parse_response_body
from .namespace import live_transport
from .probe_flow import build_probe_headers as _build_probe_headers
from .probe_flow import check_slot_onboarding_readiness as _check_slot_onboarding_readiness
from .probe_flow import probe_endpoint_reachability as _probe_endpoint_reachability
from .urls import _join_endpoint_path, _normalize_health_paths


class GenericCatalogModelAdapter:
    """Catalog-driven HTTP ``ModelAdapter`` with zero hardcoded model or routing choices.

    Consumes endpoint URLs, model names, API paths, auth header contracts, sampling
    settings, and pricing directly from ``catalogs/models.json`` entries via
    ``ModelInvocationRequest``. Credentials referenced via ``secret://`` resolve strictly
    at the outbound header-construction edge via ``SecretResolver``.
    """

    def __init__(  # noqa: PLR0913
        self,
        *,
        adapter_type: str = "openai_compatible",
        supported_adapter_types: Collection[str] | None = None,
        default_api_path: str = DEFAULT_API_PATH,
        default_auth_header: str = DEFAULT_AUTH_HEADER,
        default_auth_scheme: str = DEFAULT_AUTH_SCHEME,
        default_system_instruction: str = DEFAULT_SYSTEM_INSTRUCTION,
        default_health_paths: Sequence[str] = DEFAULT_HEALTH_PATHS,
        default_user_agent: str = DEFAULT_USER_AGENT,
        default_headers: Mapping[str, str] | None = None,
        http_transport: HttpTransportCallable | None = None,
        http_probe: HttpProbeCallable | None = None,
    ) -> None:
        cleaned_type = adapter_type.strip()
        if not cleaned_type:
            raise ValueError("adapter_type must be a non-blank string")
        self._adapter_type = cleaned_type
        if supported_adapter_types is None:
            self._supported_adapter_types = frozenset({cleaned_type})
        else:
            normalized = {
                str(item).strip() for item in supported_adapter_types if str(item).strip()
            }
            normalized.add(cleaned_type)
            self._supported_adapter_types = frozenset(normalized)
        self._default_api_path = default_api_path.strip()
        self._default_auth_header = default_auth_header.strip() or DEFAULT_AUTH_HEADER
        self._default_auth_scheme = default_auth_scheme.strip()
        self._default_system_instruction = (
            default_system_instruction.strip() or DEFAULT_SYSTEM_INSTRUCTION
        )
        self._default_health_paths = _normalize_health_paths(default_health_paths) or (
            DEFAULT_HEALTH_PATH,
        )
        self._default_user_agent = _clean_header_token(default_user_agent) or DEFAULT_USER_AGENT
        self._default_headers: dict[str, str] = _normalize_default_headers(default_headers)
        self._http_transport: HttpTransportCallable = (
            live_transport("urllib_http_transport") if http_transport is None else http_transport
        )
        self._http_probe: HttpProbeCallable = (
            live_transport("urllib_http_get_probe") if http_probe is None else http_probe
        )

    @classmethod
    def for_openai_compatible_family(  # noqa: PLR0913
        cls,
        *,
        http_transport: HttpTransportCallable | None = None,
        http_probe: HttpProbeCallable | None = None,
        default_system_instruction: str = DEFAULT_SYSTEM_INSTRUCTION,
        default_health_paths: Sequence[str] = DEFAULT_HEALTH_PATHS,
        default_user_agent: str = DEFAULT_USER_AGENT,
        default_headers: Mapping[str, str] | None = None,
    ) -> GenericCatalogModelAdapter:
        """Create a generic adapter accepting OpenAI-compatible, Ollama, LiteLLM, and vLLM slots."""
        return cls(
            adapter_type="openai_compatible",
            supported_adapter_types=OPENAI_COMPATIBLE_ADAPTER_TYPES,
            default_system_instruction=default_system_instruction,
            default_health_paths=default_health_paths,
            default_user_agent=default_user_agent,
            default_headers=default_headers,
            http_transport=http_transport,
            http_probe=http_probe,
        )

    @classmethod
    def for_catalog_models(  # noqa: PLR0913
        cls,
        models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
        *,
        http_transport: HttpTransportCallable | None = None,
        http_probe: HttpProbeCallable | None = None,
        default_system_instruction: str = DEFAULT_SYSTEM_INSTRUCTION,
        default_health_paths: Sequence[str] = DEFAULT_HEALTH_PATHS,
        default_user_agent: str = DEFAULT_USER_AGENT,
        default_headers: Mapping[str, str] | None = None,
    ) -> GenericCatalogModelAdapter:
        """Build a catalog-driven adapter supporting all HTTP adapter types declared in models."""
        raw_models = (
            models_catalog.get("models", [])
            if isinstance(models_catalog, Mapping)
            else list(models_catalog)
        )
        discovered = {
            str(entry.get("adapter_type", "")).strip()
            for entry in raw_models
            if isinstance(entry, Mapping)
            and str(entry.get("adapter_type", "")).strip() in OPENAI_COMPATIBLE_ADAPTER_TYPES
        }
        supported = discovered or set(OPENAI_COMPATIBLE_ADAPTER_TYPES)
        return cls(
            adapter_type="openai_compatible",
            supported_adapter_types=supported,
            default_system_instruction=default_system_instruction,
            default_health_paths=default_health_paths,
            default_user_agent=default_user_agent,
            default_headers=default_headers,
            http_transport=http_transport,
            http_probe=http_probe,
        )

    def _build_probe_headers(  # noqa: PLR0913
        self,
        model_entry: Mapping[str, Any],
        *,
        secret_resolver: SecretResolver | None,
        environment: str,
        extra_headers: Mapping[str, str] | None = None,
        user_agent: str | None = None,
    ) -> dict[str, str]:
        """Build redacted-edge GET probe headers resolving ``secret://`` only when configured."""
        return _build_probe_headers(
            self,
            model_entry,
            secret_resolver=secret_resolver,
            environment=environment,
            extra_headers=extra_headers,
            user_agent=user_agent,
        )

    def probe_endpoint_reachability(  # noqa: PLR0913
        self,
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
        return _probe_endpoint_reachability(
            self,
            model_entry,
            secret_resolver=secret_resolver,
            environment=environment,
            endpoint_url_override=endpoint_url_override,
            secret_ref_override=secret_ref_override,
            health_path=health_path,
            health_paths=health_paths,
            extra_headers=extra_headers,
            user_agent=user_agent,
            timeout_seconds=timeout_seconds,
            probe_transport=probe_transport,
        )

    def check_slot_onboarding_readiness(  # noqa: PLR0913
        self,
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
        return _check_slot_onboarding_readiness(
            self,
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

    @property
    def adapter_type(self) -> str:
        """Primary cataloged adapter protocol identifier."""
        return self._adapter_type

    @property
    def supported_adapter_types(self) -> frozenset[str]:
        """Cataloged ``adapter_type`` identifiers accepted by this transport adapter."""
        return self._supported_adapter_types

    def _check_secret_readiness(
        self,
        secret_ref: Any,
        secret_resolver: SecretResolver | None,
        environment: str,
    ) -> list[str]:
        """Verify ``secret_ref`` format, resolver alignment, and environment permission."""
        if secret_ref is None:
            return []
        try:
            parsed = live_transport("parse_secret_ref")(str(secret_ref))
        except ValueError as exc:
            return [str(exc)]
        issue: str | None = None
        if secret_resolver is None:
            issue = f"secret_resolver required for secret_ref {parsed.raw_ref}"
        else:
            check_fn = getattr(secret_resolver, "check_secret_ref", None)
            if callable(check_fn):
                raw_issue = check_fn(parsed.raw_ref, environment=environment)
                issue = str(raw_issue) if raw_issue else None
            elif secret_resolver.adapter_id != parsed.adapter_id:
                issue = (
                    f"secret_resolver adapter_id {secret_resolver.adapter_id!r} "
                    f"differs from secret_ref adapter {parsed.adapter_id!r}"
                )
            elif not secret_resolver.supports_environment(environment):
                issue = f"secret_resolver excludes environment {environment!r}"
        return [issue] if issue else []

    def check_readiness(
        self,
        model_entry: Mapping[str, Any],
        *,
        secret_resolver: SecretResolver | None = None,
        environment: str = "local",
    ) -> list[str]:
        """Verify catalog slot transport readiness returning empty list when ready."""
        issues: list[str] = []
        slot_adapter = str(model_entry.get("adapter_type", "")).strip()
        if slot_adapter not in self._supported_adapter_types:
            issues.append(
                f"adapter_type {slot_adapter!r} outside supported "
                f"{sorted(self._supported_adapter_types)}"
            )
        endpoint_url = model_entry.get("endpoint_url")
        if not live_transport("is_valid_http_endpoint")(endpoint_url):
            issues.append("valid http:// or https:// endpoint_url is required")
        issues.extend(
            self._check_secret_readiness(
                model_entry.get("secret_ref"),
                secret_resolver,
                environment,
            )
        )
        return issues

    def build_request_url(self, request: ModelInvocationRequest) -> str:
        """Construct the validated outbound HTTP URL from catalog ``endpoint_url`` and path."""
        if not live_transport("is_valid_http_endpoint")(request.endpoint_url):
            raise ValueError(
                f"model slot {request.model_id!r} requires a valid http(s) endpoint_url"
            )
        api_path = (
            request.api_path.strip()
            if isinstance(request.api_path, str) and request.api_path.strip()
            else self._default_api_path
        )
        return _join_endpoint_path(str(request.endpoint_url), api_path)

    def build_request_headers(
        self,
        request: ModelInvocationRequest,
        *,
        secret_resolver: SecretResolver | None = None,
    ) -> dict[str, str]:
        """Build outbound HTTP headers resolving ``secret://`` strictly at the transport edge."""
        return _build_request_headers(self, request, secret_resolver=secret_resolver)

    def build_request_payload(self, request: ModelInvocationRequest) -> dict[str, Any]:
        """Construct a provider-agnostic JSON completion body purely from ``request``."""
        return _build_request_payload(self, request)

    def parse_response_body(self, raw_body: str) -> tuple[dict[str, Any], int, int, str]:
        """Decode an HTTP response body into ``(delta, input_tokens, output_tokens, excerpt)``."""
        return _parse_response_body(raw_body)

    def invoke(
        self,
        request: ModelInvocationRequest,
        *,
        secret_resolver: SecretResolver | None = None,
    ) -> ModelInvocationResponse:
        """Execute one stateless catalog-driven HTTP model invocation."""
        return _invoke(self, request, secret_resolver=secret_resolver)
