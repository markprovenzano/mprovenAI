"""Shared adapter protocols, invocation records, and opaque secret references."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from adapters.quota_parts.headers import sanitize_quota_response_headers

from .namespace import live_contract

SECRET_REF_SCHEME = "secret://"
SECRET_REF_PATTERN = re.compile(
    r"^secret://([a-z0-9][a-z0-9_-]*)/([a-z0-9][a-z0-9_.-]*)/([A-Za-z0-9][A-Za-z0-9_.-]*)$"
)
REDACTED_SECRET_PLACEHOLDER = "[REDACTED_SECRET]"
DEFAULT_ENV_SECRET_PREFIX = "MPROVENAI_SECRET_"
_ENV_TOKEN_SANITIZE_RE = re.compile(r"[^A-Za-z0-9]+")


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
        retry_after_seconds: int | None = None,
        attempt_records: Sequence[Mapping[str, Any]] = (),
        quota_observation: Mapping[str, Any] | None = None,
        response_headers: Mapping[str, str] | None = None,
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
        self.retry_after_seconds = (
            retry_after_seconds
            if (
                isinstance(retry_after_seconds, int)
                and not isinstance(retry_after_seconds, bool)
                and retry_after_seconds >= 0
            )
            else None
        )
        self.attempt_records = tuple(
            dict(record) for record in attempt_records if isinstance(record, Mapping)
        )
        self.quota_observation = (
            dict(quota_observation) if isinstance(quota_observation, Mapping) else None
        )
        self.response_headers: dict[str, str] = sanitize_quota_response_headers(response_headers)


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
        raise ValueError(f"invalid secret_ref format ({REDACTED_SECRET_PLACEHOLDER})")
    match = SECRET_REF_PATTERN.fullmatch(cleaned)
    if match is None:
        raise ValueError(
            "secret_ref must match 'secret://<adapter_id>/<scope>/<key_name>' "
            f"(got {REDACTED_SECRET_PLACEHOLDER})"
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
        live_contract("parse_secret_ref")(secret_ref)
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
    endpoint_secret_vars: Mapping[str, str] | None = None
    upstream_model: str | None = None
    api_path: str | None = None
    auth_header: str | None = None
    auth_scheme: str | None = None
    extra_headers: Mapping[str, str] | None = None
    system_instruction: str | None = None
    secret_ref: str | None = None
    temperature: float = 0.0
    top_p: float = 1.0
    top_k: int | None = None
    max_output_tokens: int = 1024
    timeout_seconds: int = 60
    stop_sequences: tuple[str, ...] = ()
    cost_per_1m_input: float = 0.0
    cost_per_1m_output: float = 0.0
    environment: str = "local"
    provider: str = ""
    rpm_limit: int | None = None
    tpm_limit: int | None = None
    daily_request_limit: int | None = None
    quota_windows: tuple[Mapping[str, Any], ...] | None = None
    quota_bucket_key: str | None = None
    quota_pool_key: str | None = None
    base_upstream_model: str | None = None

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
    quota_observation: dict[str, Any] | None = None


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
