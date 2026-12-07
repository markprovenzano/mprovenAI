"""Isolated protocol contracts for model adapters, secret resolution, and telemetry export.

Lives strictly outside ``src/mprovenAI/`` so core harness and pure context projection
modules keep zero direct imports from external adapters or vendor SDKs. Callers compose
concrete implementations at the application edge via dependency-inverted callables
compatible with ``mprovenAI.harness.harness.run_step``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

SECRET_REF_SCHEME = "secret://"
SECRET_REF_PATTERN = re.compile(
    r"^secret://([a-z0-9][a-z0-9_-]*)/([a-z0-9][a-z0-9_.-]*)/([A-Za-z0-9][A-Za-z0-9_.-]*)$"
)
REDACTED_SECRET_PLACEHOLDER = "[REDACTED_SECRET]"


class AdapterTransportError(RuntimeError):
    """Structured, redacted model-transport error supporting catalog fallback and resilience."""

    def __init__(  # noqa: PLR0913
        self,
        message: str,
        *,
        failure_id: str = "model_unavailable",
        model_id: str = "",
        retryable: bool = True,
        status_code: int | None = None,
        attempted_models: Sequence[str] = (),
        plain_english_guidance: str = "",
    ) -> None:
        super().__init__(message)
        self.failure_id = failure_id.strip() or "model_unavailable"
        self.model_id = model_id.strip()
        self.retryable = bool(retryable)
        self.status_code = status_code
        self.attempted_models = tuple(
            str(item).strip() for item in attempted_models if str(item).strip()
        )
        self.plain_english_guidance = plain_english_guidance.strip()


class SecretValue:
    """Opaque credential container that redacts its string representations.

    Keeps resolved secret material isolated at the outbound adapter edge so logs,
    tracebacks, repr formatting, and telemetry streams show only a redacted marker.
    """

    __slots__ = ("_raw_value", "_ref")

    def __init__(self, raw_value: str, *, ref: str) -> None:
        if not isinstance(raw_value, str) or not raw_value:
            raise ValueError("secret value must be a non-empty string")
        self._raw_value = raw_value
        self._ref = ref

    @property
    def ref(self) -> str:
        """Return the logical ``secret://`` reference associated with this value."""
        return self._ref

    def reveal(self) -> str:
        """Return the raw credential strictly at the outbound adapter transport edge."""
        return self._raw_value

    def __str__(self) -> str:
        return REDACTED_SECRET_PLACEHOLDER

    def __repr__(self) -> str:
        return f"SecretValue(ref={self._ref!r}, value={REDACTED_SECRET_PLACEHOLDER!r})"


@dataclass(frozen=True)
class ParsedSecretRef:
    """Validated components of an opaque ``secret://<adapter_id>/<scope>/<key_name>`` URI."""

    raw_ref: str
    adapter_id: str
    scope: str
    key_name: str


def parse_secret_ref(secret_ref: str) -> ParsedSecretRef:
    """Validate and parse a structured ``secret://`` URI without resolving raw credentials."""
    if not isinstance(secret_ref, str):
        raise ValueError("secret_ref must be a string")
    cleaned = secret_ref.strip()
    if ".." in cleaned or cleaned != secret_ref:
        raise ValueError(f"invalid secret_ref format: {secret_ref!r}")
    match = SECRET_REF_PATTERN.fullmatch(cleaned)
    if match is None:
        raise ValueError(
            f"secret_ref must match 'secret://<adapter_id>/<scope>/<key_name>': {secret_ref!r}"
        )
    adapter_id, scope, key_name = match.groups()
    return ParsedSecretRef(
        raw_ref=cleaned,
        adapter_id=adapter_id,
        scope=scope,
        key_name=key_name,
    )


def is_valid_secret_ref(secret_ref: Any) -> bool:
    """Return True when ``secret_ref`` matches the strict ``secret://`` URI contract."""
    if not isinstance(secret_ref, str):
        return False
    try:
        parse_secret_ref(secret_ref)
    except ValueError:
        return False
    return True


@runtime_checkable
class SecretResolver(Protocol):
    """Protocol implemented by external secret-store adapters in ``catalogs/secrets.json``."""

    @property
    def adapter_id(self) -> str:
        """Cataloged secret-store adapter identifier (for example ``openbao`` or ``os_keyring``)."""
        ...

    def supports_environment(self, environment: str) -> bool:
        """Return True when this resolver is authorized for ``environment``."""
        ...

    def resolve(self, secret_ref: str, *, environment: str = "local") -> SecretValue:
        """Resolve a validated ``secret://`` reference into an opaque ``SecretValue``."""
        ...


class SecretResolverRegistry:
    """Catalog-driven registry dispatching ``secret://`` URIs across selectable secret backends.

    Allows callers to register multiple ``SecretResolver`` implementations (for example
    ``os_keyring``, ``bitwarden``, ``openbao``, ``infisical``) and optionally validate
    allowed environments against ``catalogs/secrets.json`` with zero hardcoded backend choice.
    """

    def __init__(
        self,
        resolvers: Sequence[SecretResolver] = (),
        *,
        secrets_catalog: Mapping[str, Any] | None = None,
    ) -> None:
        self._resolvers: dict[str, SecretResolver] = {}
        self._catalog_entries: dict[str, Mapping[str, Any]] = {}
        if isinstance(secrets_catalog, Mapping):
            raw_adapters = secrets_catalog.get("adapters", [])
            if isinstance(raw_adapters, list):
                for entry in raw_adapters:
                    if isinstance(entry, Mapping):
                        adapter_id = _optional_clean_str(entry.get("id"))
                        if adapter_id is not None:
                            self._catalog_entries[adapter_id] = entry
        for resolver in resolvers:
            self.register(resolver)

    def register(self, resolver: SecretResolver) -> None:
        """Register one ``SecretResolver`` keyed by its cataloged ``adapter_id``."""
        adapter_id = resolver.adapter_id.strip()
        if not adapter_id:
            raise ValueError("secret resolver requires a non-blank adapter_id")
        self._resolvers[adapter_id] = resolver

    @property
    def adapter_id(self) -> str:
        """Registry identifier satisfying the ``SecretResolver`` protocol."""
        return "registry"

    @property
    def registered_adapter_ids(self) -> tuple[str, ...]:
        """Return sorted cataloged secret-store adapter identifiers currently registered."""
        return tuple(sorted(self._resolvers))

    def supports_environment(self, environment: str) -> bool:
        """Return True when at least one registered resolver supports ``environment``."""
        return any(
            self._environment_allowed(adapter_id, resolver, environment)
            for adapter_id, resolver in self._resolvers.items()
        )

    def _environment_allowed(
        self,
        adapter_id: str,
        resolver: SecretResolver,
        environment: str,
    ) -> bool:
        """Check both resolver support and optional ``catalogs/secrets.json`` constraints."""
        if not resolver.supports_environment(environment):
            return False
        catalog_entry = self._catalog_entries.get(adapter_id)
        if catalog_entry is None:
            return True
        allowed = catalog_entry.get("allowed_environments")
        if isinstance(allowed, list) and allowed:
            return environment in allowed
        return True

    def check_secret_ref(self, secret_ref: str, *, environment: str = "local") -> str | None:
        """Return a diagnostic string when ``secret_ref`` lacks an eligible backend, else None."""
        try:
            parsed = parse_secret_ref(secret_ref)
        except ValueError as exc:
            return str(exc)
        if self._catalog_entries and parsed.adapter_id not in self._catalog_entries:
            return f"secret adapter {parsed.adapter_id!r} absent from catalogs/secrets.json"
        resolver = self._resolvers.get(parsed.adapter_id)
        if resolver is None:
            return (
                f"secret backend {parsed.adapter_id!r} is unconfigured "
                f"(available: {list(self.registered_adapter_ids)})"
            )
        if not self._environment_allowed(parsed.adapter_id, resolver, environment):
            return f"secret backend {parsed.adapter_id!r} excludes environment {environment!r}"
        return None

    def resolve(self, secret_ref: str, *, environment: str = "local") -> SecretValue:
        """Dispatch a validated ``secret://`` URI to its matching registered backend."""
        issue = self.check_secret_ref(secret_ref, environment=environment)
        if issue is not None:
            raise PermissionError(issue)
        parsed = parse_secret_ref(secret_ref)
        return self._resolvers[parsed.adapter_id].resolve(
            parsed.raw_ref,
            environment=environment,
        )


@dataclass(frozen=True)
class ModelInvocationRequest:
    """Provider-agnostic model request carrying only projected data and opaque ``secret_ref``."""

    model_id: str
    adapter_type: str
    projected_slice: Mapping[str, Any]
    projected_prompt: str
    output_schema: Mapping[str, Any] | None = None
    endpoint_url: str | None = None
    upstream_model: str | None = None
    api_path: str | None = None
    auth_header: str | None = None
    auth_scheme: str | None = None
    extra_headers: Mapping[str, str] | None = None
    system_instruction: str | None = None
    secret_ref: str | None = None
    temperature: float = 0.0
    top_p: float = 1.0
    max_output_tokens: int = 1024
    timeout_seconds: int = 60
    stop_sequences: tuple[str, ...] = ()
    cost_per_1m_input: float = 0.0
    cost_per_1m_output: float = 0.0
    environment: str = "local"

    @property
    def effective_model_name(self) -> str:
        """Return ``upstream_model`` when provided, otherwise ``model_id``."""
        if isinstance(self.upstream_model, str) and self.upstream_model.strip():
            return self.upstream_model.strip()
        return self.model_id


@dataclass(frozen=True)
class ModelInvocationResponse:
    """Structured outcome returned by a ``ModelAdapter`` implementation."""

    model_id: str
    delta: dict[str, Any]
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    estimated_cost_usd: float = 0.0
    raw_text_redacted: str = ""


@runtime_checkable
class ModelAdapter(Protocol):
    """Protocol implemented by external inference adapters matching ``catalogs/models.json``."""

    @property
    def adapter_type(self) -> str:
        """Cataloged adapter protocol type (for example ``ollama``, ``litellm``, or custom)."""
        ...

    def check_readiness(
        self,
        model_entry: Mapping[str, Any],
        *,
        secret_resolver: SecretResolver | None = None,
        environment: str = "local",
    ) -> list[str]:
        """Verify runtime readiness for ``model_entry`` returning empty list when ready."""
        ...

    def invoke(
        self,
        request: ModelInvocationRequest,
        *,
        secret_resolver: SecretResolver | None = None,
    ) -> ModelInvocationResponse:
        """Execute a single stateless model invocation from ``request``."""
        ...


@dataclass(frozen=True)
class TelemetryExportResult:
    """Outcome summary returned by an external ``TelemetryExporter``."""

    telemetry_id: str
    exported: bool
    redacted: bool
    destination: str
    detail: str = ""


@runtime_checkable
class TelemetryExporter(Protocol):
    """Protocol implemented by external telemetry exporters in ``catalogs/telemetry.json``."""

    @property
    def adapter_type(self) -> str:
        """Cataloged exporter adapter type (for example ``stdout_json`` or ``otel_http``)."""
        ...

    def export_trajectory(
        self,
        record: Mapping[str, Any],
        *,
        secret_resolver: SecretResolver | None = None,
    ) -> TelemetryExportResult:
        """Export one redacted, schema-valid ``rl_trajectory_record`` payload."""
        ...

    def export_roadblock(
        self,
        record: Mapping[str, Any],
        *,
        secret_resolver: SecretResolver | None = None,
    ) -> TelemetryExportResult:
        """Export one redacted, schema-valid ``roadblock_record`` payload."""
        ...


def _optional_clean_str(value: Any) -> str | None:
    """Return a stripped non-empty string or None."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def build_model_request_from_catalog(  # noqa: PLR0913
    model_entry: Mapping[str, Any],
    projected_slice: Mapping[str, Any],
    *,
    output_schema: Mapping[str, Any] | None = None,
    environment: str = "local",
    upstream_model_override: str | None = None,
    endpoint_url_override: str | None = None,
    system_instruction: str | None = None,
    extra_headers: Mapping[str, str] | None = None,
) -> ModelInvocationRequest:
    """Construct a ``ModelInvocationRequest`` purely from a catalog slot and projected slice."""
    secret_ref = _optional_clean_str(model_entry.get("secret_ref"))
    if secret_ref is not None:
        parse_secret_ref(secret_ref)
    raw_stops = model_entry.get("stop_sequences", [])
    stops = tuple(str(item) for item in raw_stops) if isinstance(raw_stops, list) else ()
    endpoint = _optional_clean_str(endpoint_url_override) or _optional_clean_str(
        model_entry.get("endpoint_url")
    )
    upstream = _optional_clean_str(upstream_model_override) or _optional_clean_str(
        model_entry.get("upstream_model")
    )
    prompt = json.dumps(dict(projected_slice), sort_keys=True)
    return ModelInvocationRequest(
        model_id=str(model_entry["model_id"]),
        adapter_type=str(model_entry.get("adapter_type", "")),
        projected_slice=dict(projected_slice),
        projected_prompt=prompt,
        output_schema=output_schema,
        endpoint_url=endpoint,
        upstream_model=upstream,
        api_path=_optional_clean_str(model_entry.get("api_path")),
        auth_header=_optional_clean_str(model_entry.get("auth_header")),
        auth_scheme=_optional_clean_str(model_entry.get("auth_scheme")),
        extra_headers=dict(extra_headers) if isinstance(extra_headers, Mapping) else None,
        system_instruction=_optional_clean_str(system_instruction),
        secret_ref=secret_ref,
        temperature=float(model_entry.get("temperature", 0.0)),
        top_p=float(model_entry.get("top_p", 1.0)),
        max_output_tokens=int(model_entry.get("max_output_tokens", 1024)),
        timeout_seconds=int(model_entry.get("timeout_seconds", 60)),
        stop_sequences=stops,
        cost_per_1m_input=float(model_entry.get("cost_per_1m_input", 0.0)),
        cost_per_1m_output=float(model_entry.get("cost_per_1m_output", 0.0)),
        environment=environment,
    )


def build_step_handler_from_adapter(  # noqa: PLR0913
    adapter: ModelAdapter,
    model_entry: Mapping[str, Any],
    *,
    secret_resolver: SecretResolver | None = None,
    output_schema: Mapping[str, Any] | None = None,
    environment: str = "local",
    upstream_model_override: str | None = None,
    endpoint_url_override: str | None = None,
    system_instruction: str | None = None,
    on_response: Callable[[ModelInvocationResponse], None] | None = None,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Wrap a ``ModelAdapter`` into a ``StepHandler`` callable without coupling core to adapters."""

    def _handler(projected_slice: dict[str, Any]) -> dict[str, Any]:
        request = build_model_request_from_catalog(
            model_entry,
            projected_slice,
            output_schema=output_schema,
            environment=environment,
            upstream_model_override=upstream_model_override,
            endpoint_url_override=endpoint_url_override,
            system_instruction=system_instruction,
        )
        response = adapter.invoke(request, secret_resolver=secret_resolver)
        if on_response is not None:
            on_response(response)
        return dict(response.delta)

    return _handler


def _index_models_catalog(
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]]:
    """Index model catalog entries by ``model_id``."""
    if isinstance(models_catalog, Mapping):
        return {str(k).strip(): v for k, v in models_catalog.items() if str(k).strip()}
    indexed: dict[str, Mapping[str, Any]] = {}
    for entry in models_catalog:
        model_id = _optional_clean_str(entry.get("model_id"))
        if model_id is not None:
            indexed[model_id] = entry
    return indexed


def expand_catalog_fallback_chain(
    seed_model_ids: Sequence[str],
    models_by_id: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Expand candidate ``model_id`` seeds along acyclic catalog ``fallback_chain`` edges."""
    ordered: list[str] = []
    visited: set[str] = set()
    queue = [str(item).strip() for item in seed_model_ids if isinstance(item, str) and item.strip()]
    while queue:
        current = queue.pop(0)
        if current in visited:
            continue
        visited.add(current)
        if current not in models_by_id:
            continue
        ordered.append(current)
        fallbacks = models_by_id[current].get("fallback_chain", [])
        if isinstance(fallbacks, list):
            for target in fallbacks:
                cleaned = _optional_clean_str(target)
                if cleaned is not None and cleaned not in visited:
                    queue.append(cleaned)
    return ordered


def _resolve_adapter_for_slot(
    adapters: ModelAdapter | Mapping[str, ModelAdapter],
    adapter_type: str,
) -> ModelAdapter | None:
    """Resolve one ``ModelAdapter`` instance for ``adapter_type`` from single or mapped input."""
    if isinstance(adapters, Mapping):
        return adapters.get(adapter_type)
    return adapters


def _classify_fallback_exception(exc: Exception, model_id: str) -> tuple[str, bool, str]:
    """Return ``(failure_id, retryable, detail)`` for one failed fallback slot attempt."""
    if isinstance(exc, AdapterTransportError):
        return exc.failure_id, exc.retryable, str(exc)
    if isinstance(exc, TimeoutError):
        return "provider_timeout", True, f"{model_id}: request timed out"
    if isinstance(exc, ConnectionError | OSError):
        return "model_unavailable", True, f"{model_id}: endpoint unreachable"
    if isinstance(exc, PermissionError):
        return "model_unavailable", False, f"{model_id}: {exc}"
    return "model_unavailable", False, f"{model_id}: {exc}"


def _build_exhausted_guidance(
    attempted: Sequence[str],
    failure_id: str,
) -> str:
    """Build clear plain-English next-step guidance when every fallback slot is unavailable."""
    slots_text = ", ".join(attempted) if attempted else "none configured"
    if failure_id == "rate_limit_exceeded":
        return (
            f"All candidate model slots ({slots_text}) reached their rate or quota ceiling. "
            "Wait for quota cooldown, select an available local slot in catalogs/models.json, "
            "or adjust budget bounds in user configuration."
        )
    if failure_id == "provider_timeout":
        return (
            f"All candidate model slots ({slots_text}) timed out before responding. "
            "Confirm the local or routed inference server is responsive, or increase "
            "timeout_seconds on the selected entry in catalogs/models.json."
        )
    return (
        f"No candidate model slot ({slots_text}) could be reached automatically. "
        "Start a local inference runtime (such as Ollama or vLLM), verify endpoint_url "
        "and secret:// backend configuration in catalogs/models.json and catalogs/secrets.json, "
        "or switch to another selectable slot."
    )


def _try_fallback_slot(  # noqa: PLR0913
    slot_id: str,
    model_entry: Mapping[str, Any],
    projected_slice: dict[str, Any],
    *,
    adapters: ModelAdapter | Mapping[str, ModelAdapter],
    secret_resolver: SecretResolver | None,
    output_schema: Mapping[str, Any] | None,
    environment: str,
    upstream_override: str | None,
    endpoint_override: str | None,
    system_instruction: str | None,
) -> tuple[ModelInvocationResponse | None, tuple[str, bool, str] | None]:
    """Attempt one catalog slot returning ``(response, None)`` or ``(None, failure_tuple)``."""
    adapter = _resolve_adapter_for_slot(adapters, str(model_entry.get("adapter_type", "")).strip())
    if adapter is None:
        return None, ("model_unavailable", False, f"{slot_id}: matching adapter unconfigured")
    readiness = adapter.check_readiness(
        model_entry,
        secret_resolver=secret_resolver,
        environment=environment,
    )
    if readiness:
        return None, ("model_unavailable", False, f"{slot_id}: readiness {'; '.join(readiness)}")
    request = build_model_request_from_catalog(
        model_entry,
        projected_slice,
        output_schema=output_schema,
        environment=environment,
        upstream_model_override=upstream_override,
        endpoint_url_override=endpoint_override,
        system_instruction=system_instruction,
    )
    try:
        response = adapter.invoke(request, secret_resolver=secret_resolver)
    except (
        AdapterTransportError,
        TimeoutError,
        ConnectionError,
        OSError,
        PermissionError,
        ValueError,
    ) as exc:
        return None, _classify_fallback_exception(exc, slot_id)
    return response, None


def _notify_attempt(
    on_attempt: Callable[[dict[str, Any]], None] | None,
    payload: dict[str, Any],
) -> None:
    """Invoke optional attempt telemetry callback."""
    if on_attempt is not None:
        on_attempt(payload)


def _execute_fallback_chain(  # noqa: PLR0913
    ordered_ids: Sequence[str],
    models_by_id: Mapping[str, Mapping[str, Any]],
    projected_slice: dict[str, Any],
    *,
    adapters: ModelAdapter | Mapping[str, ModelAdapter],
    secret_resolver: SecretResolver | None,
    output_schema: Mapping[str, Any] | None,
    environment: str,
    upstreams: Mapping[str, str],
    endpoints: Mapping[str, str],
    system_instruction: str | None,
    on_response: Callable[[ModelInvocationResponse], None] | None,
    on_attempt: Callable[[dict[str, Any]], None] | None,
) -> dict[str, Any]:
    """Walk ``ordered_ids`` sequentially and raise ``AdapterTransportError`` when all fail."""
    attempted: list[str] = []
    errors: list[str] = []
    primary_failure = "model_unavailable"
    any_retryable = False

    for slot_id in ordered_ids:
        attempted.append(slot_id)
        response, failure = _try_fallback_slot(
            slot_id,
            models_by_id[slot_id],
            projected_slice,
            adapters=adapters,
            secret_resolver=secret_resolver,
            output_schema=output_schema,
            environment=environment,
            upstream_override=upstreams.get(slot_id),
            endpoint_override=endpoints.get(slot_id),
            system_instruction=system_instruction,
        )
        if response is not None:
            _notify_attempt(on_attempt, {"model_id": slot_id, "status": "succeeded"})
            if on_response is not None:
                on_response(response)
            return dict(response.delta)
        assert failure is not None
        fid, retryable, detail = failure
        if not errors or fid == "rate_limit_exceeded":
            primary_failure = fid
        any_retryable = any_retryable or retryable
        errors.append(detail)
        _notify_attempt(
            on_attempt,
            {
                "model_id": slot_id,
                "status": "failed",
                "failure_id": fid,
                "retryable": retryable,
                "detail": detail,
            },
        )

    guidance = _build_exhausted_guidance(attempted, primary_failure)
    summary = "; ".join(errors) if errors else "zero matching model slots available in catalog"
    last_slot = attempted[-1] if attempted else ""
    raise AdapterTransportError(
        f"all catalog fallback slots unavailable ({summary})",
        failure_id=primary_failure,
        model_id=last_slot,
        retryable=any_retryable,
        attempted_models=attempted,
        plain_english_guidance=guidance,
    )


def build_fallback_step_handler(  # noqa: PLR0913
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Mapping[str, Any]],
    candidate_model_ids: Sequence[str],
    adapters: ModelAdapter | Mapping[str, ModelAdapter],
    *,
    secret_resolver: SecretResolver | None = None,
    output_schema: Mapping[str, Any] | None = None,
    environment: str = "local",
    upstream_model_overrides: Mapping[str, str] | None = None,
    endpoint_url_overrides: Mapping[str, str] | None = None,
    system_instruction: str | None = None,
    on_response: Callable[[ModelInvocationResponse], None] | None = None,
    on_attempt: Callable[[dict[str, Any]], None] | None = None,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Build a ``StepHandler`` walking catalog-declared ``fallback_chain`` slots dynamically."""
    models_by_id = _index_models_catalog(models_catalog)
    ordered_ids = expand_catalog_fallback_chain(candidate_model_ids, models_by_id)
    upstreams = dict(upstream_model_overrides or {})
    endpoints = dict(endpoint_url_overrides or {})

    def _handler(projected_slice: dict[str, Any]) -> dict[str, Any]:
        return _execute_fallback_chain(
            ordered_ids,
            models_by_id,
            projected_slice,
            adapters=adapters,
            secret_resolver=secret_resolver,
            output_schema=output_schema,
            environment=environment,
            upstreams=upstreams,
            endpoints=endpoints,
            system_instruction=system_instruction,
            on_response=on_response,
            on_attempt=on_attempt,
        )

    return _handler


def build_telemetry_callback(
    exporter: TelemetryExporter,
    *,
    secret_resolver: SecretResolver | None = None,
    on_export: Callable[[TelemetryExportResult], None] | None = None,
) -> Callable[[Mapping[str, Any]], None]:
    """Wrap a ``TelemetryExporter`` into a ``TelemetryCallback`` for ``run_step``."""

    def _callback(record: Mapping[str, Any]) -> None:
        result = exporter.export_trajectory(record, secret_resolver=secret_resolver)
        if on_export is not None:
            on_export(result)

    return _callback


def build_roadblock_callback(
    exporter: TelemetryExporter,
    *,
    secret_resolver: SecretResolver | None = None,
    on_export: Callable[[TelemetryExportResult], None] | None = None,
) -> Callable[[Mapping[str, Any]], None]:
    """Wrap a ``TelemetryExporter`` into a ``RoadblockCallback`` for ``run_step``."""

    def _callback(record: Mapping[str, Any]) -> None:
        result = exporter.export_roadblock(record, secret_resolver=secret_resolver)
        if on_export is not None:
            on_export(result)

    return _callback
