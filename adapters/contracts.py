"""Isolated protocol contracts for model adapters, secret resolution, and telemetry export.

Lives strictly outside ``src/mprovenAI/`` so core harness and pure context projection
modules keep zero direct imports from external adapters or vendor SDKs. Callers compose
concrete implementations at the application edge via dependency-inverted callables
compatible with ``mprovenAI.harness.harness.run_step``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

SECRET_REF_SCHEME = "secret://"
SECRET_REF_PATTERN = re.compile(
    r"^secret://([a-z0-9][a-z0-9_-]*)/([a-z0-9][a-z0-9_.-]*)/([A-Za-z0-9][A-Za-z0-9_.-]*)$"
)
REDACTED_SECRET_PLACEHOLDER = "[REDACTED_SECRET]"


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
