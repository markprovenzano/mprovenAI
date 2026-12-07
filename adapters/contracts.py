"""Isolated protocol contracts for model adapters, secret resolution, and telemetry export.

Lives strictly outside ``src/mprovenAI/`` so core harness and pure context projection
modules keep zero direct imports from external adapters or vendor SDKs. Callers compose
concrete implementations at the application edge via dependency-inverted callables
compatible with ``mprovenAI.harness.harness.run_step``.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

DEFAULT_MODEL_CAPABILITIES_CATALOG_PATH = Path("catalogs/model_capabilities.json")
DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH = Path("catalogs/onboarding_profiles.json")
_CAPABILITY_LABEL_KEYS = (
    "runtime_class",
    "provider_family",
    "workflow_roles",
    "strengths",
    "speed_tier",
    "cost_profile",
)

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
            dict(rec) for rec in attempt_records if isinstance(rec, Mapping)
        )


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

    def get_resolver(self, adapter_id: str) -> SecretResolver | None:
        """Return the registered ``SecretResolver`` for ``adapter_id`` or None when absent."""
        return self._resolvers.get(adapter_id.strip())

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


def _merge_header_layers(
    model_entry: Mapping[str, Any],
    extra_headers: Mapping[str, str] | None,
) -> dict[str, str] | None:
    """Merge catalog ``default_headers``/``user_agent`` with caller ``extra_headers``."""
    merged: dict[str, str] = {}
    keys_by_lower: dict[str, str] = {}

    def _put(raw_key: Any, raw_val: Any) -> None:
        key = _optional_clean_str(raw_key)
        val = _optional_clean_str(raw_val)
        if key is None or val is None:
            return
        lower = key.lower()
        prior = keys_by_lower.get(lower)
        if prior is not None and prior != key:
            merged.pop(prior, None)
        merged[key] = val
        keys_by_lower[lower] = key

    catalog_headers = model_entry.get("default_headers")
    if isinstance(catalog_headers, Mapping):
        for key, value in catalog_headers.items():
            _put(key, value)
    catalog_ua = _optional_clean_str(model_entry.get("user_agent"))
    if catalog_ua is not None:
        _put("User-Agent", catalog_ua)
    if isinstance(extra_headers, Mapping):
        for key, value in extra_headers.items():
            _put(key, value)
    return merged or None


def build_model_request_from_catalog(  # noqa: PLR0913
    model_entry: Mapping[str, Any],
    projected_slice: Mapping[str, Any],
    *,
    output_schema: Mapping[str, Any] | None = None,
    environment: str = "local",
    upstream_model_override: str | None = None,
    endpoint_url_override: str | None = None,
    secret_ref_override: str | None = None,
    system_instruction: str | None = None,
    extra_headers: Mapping[str, str] | None = None,
) -> ModelInvocationRequest:
    """Construct a ``ModelInvocationRequest`` purely from a catalog slot and projected slice."""
    secret_ref = _optional_clean_str(secret_ref_override) or _optional_clean_str(
        model_entry.get("secret_ref")
    )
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
    merged_headers = _merge_header_layers(model_entry, extra_headers)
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
        extra_headers=merged_headers,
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


class _AdapterStepHandler:
    """Stateless-leaning callable wrapping one ``ModelAdapter`` with duck-typed metrics."""

    def __init__(  # noqa: PLR0913
        self,
        adapter: ModelAdapter,
        model_entry: Mapping[str, Any],
        *,
        secret_resolver: SecretResolver | None,
        output_schema: Mapping[str, Any] | None,
        environment: str,
        upstream_model_override: str | None,
        endpoint_url_override: str | None,
        secret_ref_override: str | None,
        system_instruction: str | None,
        on_response: Callable[[ModelInvocationResponse], None] | None,
    ) -> None:
        self._adapter = adapter
        self._model_entry = model_entry
        self._secret_resolver = secret_resolver
        self._output_schema = output_schema
        self._environment = environment
        self._upstream_override = upstream_model_override
        self._endpoint_override = endpoint_url_override
        self._secret_ref_override = secret_ref_override
        self._system_instruction = system_instruction
        self._on_response = on_response
        self.last_invocation_metrics: dict[str, Any] | None = None

    def __call__(self, projected_slice: dict[str, Any]) -> dict[str, Any]:
        self.last_invocation_metrics = None
        request = build_model_request_from_catalog(
            self._model_entry,
            projected_slice,
            output_schema=self._output_schema,
            environment=self._environment,
            upstream_model_override=self._upstream_override,
            endpoint_url_override=self._endpoint_override,
            secret_ref_override=self._secret_ref_override,
            system_instruction=self._system_instruction,
        )
        try:
            response = self._adapter.invoke(request, secret_resolver=self._secret_resolver)
        except AdapterTransportError as exc:
            slot_id = exc.model_id or request.model_id
            attempted = list(exc.attempted_models) if exc.attempted_models else [slot_id]
            records = (
                list(exc.attempt_records)
                if exc.attempt_records
                else [
                    {
                        "model_id": slot_id,
                        "status": "failed",
                        "failure_id": exc.failure_id,
                        "retryable": exc.retryable,
                        "retry_after_seconds": exc.retry_after_seconds,
                    }
                ]
            )
            self.last_invocation_metrics = {
                "model_id": slot_id,
                "input_tokens": 0,
                "output_tokens": 0,
                "estimated_cost_usd": 0.0,
                "latency_ms": 0,
                "attempted_models": attempted,
                "attempt_records": records,
            }
            raise
        self.last_invocation_metrics = {
            "model_id": response.model_id,
            "delegation_tier": _optional_clean_str(self._model_entry.get("delegation_tier")),
            "input_tokens": response.input_tokens,
            "output_tokens": response.output_tokens,
            "estimated_cost_usd": response.estimated_cost_usd,
            "latency_ms": response.latency_ms,
            "attempted_models": [response.model_id],
            "attempt_records": [
                {
                    "model_id": response.model_id,
                    "status": "succeeded",
                    "input_tokens": response.input_tokens,
                    "output_tokens": response.output_tokens,
                    "estimated_cost_usd": response.estimated_cost_usd,
                    "latency_ms": response.latency_ms,
                }
            ],
        }
        if self._on_response is not None:
            self._on_response(response)
        return dict(response.delta)


def build_step_handler_from_adapter(  # noqa: PLR0913
    adapter: ModelAdapter,
    model_entry: Mapping[str, Any],
    *,
    secret_resolver: SecretResolver | None = None,
    output_schema: Mapping[str, Any] | None = None,
    environment: str = "local",
    upstream_model_override: str | None = None,
    endpoint_url_override: str | None = None,
    secret_ref_override: str | None = None,
    system_instruction: str | None = None,
    on_response: Callable[[ModelInvocationResponse], None] | None = None,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Wrap a ``ModelAdapter`` into a ``StepHandler`` callable without coupling core to adapters."""
    return _AdapterStepHandler(
        adapter,
        model_entry,
        secret_resolver=secret_resolver,
        output_schema=output_schema,
        environment=environment,
        upstream_model_override=upstream_model_override,
        endpoint_url_override=endpoint_url_override,
        secret_ref_override=secret_ref_override,
        system_instruction=system_instruction,
        on_response=on_response,
    )


def _index_models_catalog(
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
) -> dict[str, Mapping[str, Any]]:
    """Index model catalog entries by ``model_id`` from a list, catalog root dict, or mapping."""
    if isinstance(models_catalog, Mapping):
        raw_models = models_catalog.get("models")
        if isinstance(raw_models, list):
            return _index_models_catalog(raw_models)
        return {
            str(k).strip(): v
            for k, v in models_catalog.items()
            if str(k).strip() and isinstance(v, Mapping)
        }
    indexed: dict[str, Mapping[str, Any]] = {}
    for entry in models_catalog:
        if not isinstance(entry, Mapping):
            continue
        model_id = _optional_clean_str(entry.get("model_id"))
        if model_id is not None:
            indexed[model_id] = entry
    return indexed


def _apply_slot_overrides(
    model_entry: Mapping[str, Any],
    *,
    endpoint_override: str | None = None,
    upstream_override: str | None = None,
    secret_ref_override: str | None = None,
) -> dict[str, Any]:
    """Return a copy of ``model_entry`` applying optional user endpoint/model/secret overrides."""
    effective = dict(model_entry)
    clean_ep = _optional_clean_str(endpoint_override)
    if clean_ep is not None:
        effective["endpoint_url"] = clean_ep
    clean_up = _optional_clean_str(upstream_override)
    if clean_up is not None:
        effective["upstream_model"] = clean_up
    clean_sec = _optional_clean_str(secret_ref_override)
    if clean_sec is not None:
        effective["secret_ref"] = clean_sec
    return effective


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


def _classify_fallback_exception(
    exc: Exception,
    model_id: str,
) -> tuple[str, bool, str, int | None]:
    """Return ``(failure_id, retryable, detail, retry_after)`` for a failed fallback attempt."""
    if isinstance(exc, AdapterTransportError):
        return exc.failure_id, exc.retryable, str(exc), exc.retry_after_seconds
    if isinstance(exc, TimeoutError):
        return "provider_timeout", True, f"{model_id}: request timed out", None
    if isinstance(exc, ConnectionError | OSError):
        return "model_unavailable", True, f"{model_id}: endpoint unreachable", None
    if isinstance(exc, PermissionError):
        return "model_unavailable", False, f"{model_id}: {exc}", None
    return "model_unavailable", False, f"{model_id}: {exc}", None


def _slot_blocked_by_usage(
    slot_id: str,
    usage_snapshot: Mapping[str, Any] | None,
) -> str | None:
    """Return skip reason when ``usage_snapshot`` marks ``slot_id`` unready or in cooldown."""
    if not isinstance(usage_snapshot, Mapping):
        return None
    raw_models = usage_snapshot.get("models")
    if not isinstance(raw_models, list):
        return None
    snap_at = usage_snapshot.get("snapshot_at_utc")
    for entry in raw_models:
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("model_id", "")).strip() != slot_id:
            continue
        health = str(entry.get("health_status", "healthy")).strip()
        if health in {"unavailable", "rate_limited"}:
            return f"{slot_id}: skipped via usage_snapshot ({health})"
        cooldown = entry.get("cooldown_until_utc")
        if isinstance(cooldown, str) and isinstance(snap_at, str) and cooldown > snap_at:
            return f"{slot_id}: skipped via usage_snapshot cooldown until {cooldown}"
    return None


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
        "Start a local inference runtime (such as Ollama 'ollama serve' or vLLM), or "
        "configure cloud endpoint_url_overrides and secret_ref_overrides pointing to "
        "bitwarden, os_keyring, or local_env from catalogs/secrets.json."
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
    secret_ref_override: str | None,
    system_instruction: str | None,
) -> tuple[ModelInvocationResponse | None, tuple[str, bool, str, int | None] | None]:
    """Attempt one catalog slot returning ``(response, None)`` or ``(None, failure_tuple)``."""
    adapter = _resolve_adapter_for_slot(adapters, str(model_entry.get("adapter_type", "")).strip())
    if adapter is None:
        return None, ("model_unavailable", False, f"{slot_id}: matching adapter unconfigured", None)
    effective_entry = _apply_slot_overrides(
        model_entry,
        endpoint_override=endpoint_override,
        upstream_override=upstream_override,
        secret_ref_override=secret_ref_override,
    )
    readiness = adapter.check_readiness(
        effective_entry,
        secret_resolver=secret_resolver,
        environment=environment,
    )
    if readiness:
        return None, (
            "model_unavailable",
            False,
            f"{slot_id}: readiness {'; '.join(readiness)}",
            None,
        )
    request = build_model_request_from_catalog(
        effective_entry,
        projected_slice,
        output_schema=output_schema,
        environment=environment,
        upstream_model_override=upstream_override,
        endpoint_url_override=endpoint_override,
        secret_ref_override=secret_ref_override,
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
        KeyError,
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


def _usage_skip_enabled(usage_update_policy: Mapping[str, Any] | None) -> bool:
    """Return True unless ``usage_update_policy`` explicitly disables live usage skipping."""
    if not isinstance(usage_update_policy, Mapping):
        return True
    return str(usage_update_policy.get("mode", "none")).strip().lower() != "none"


def _build_fallback_metrics(
    *,
    model_id: str,
    response: ModelInvocationResponse | None,
    attempted: Sequence[str],
    attempt_records: Sequence[dict[str, Any]],
    delegation_tier: str | None = None,
) -> dict[str, Any]:
    """Build compact duck-typed invocation metrics for harness telemetry capture."""
    return {
        "model_id": model_id,
        "delegation_tier": delegation_tier,
        "input_tokens": response.input_tokens if response is not None else 0,
        "output_tokens": response.output_tokens if response is not None else 0,
        "estimated_cost_usd": response.estimated_cost_usd if response is not None else 0.0,
        "latency_ms": response.latency_ms if response is not None else 0,
        "attempted_models": list(attempted),
        "attempt_records": [dict(rec) for rec in attempt_records],
    }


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
    secret_refs: Mapping[str, str],
    system_instruction: str | None,
    on_response: Callable[[ModelInvocationResponse], None] | None,
    on_attempt: Callable[[dict[str, Any]], None] | None,
    usage_snapshot: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Walk ``ordered_ids`` sequentially and raise ``AdapterTransportError`` when all fail."""
    attempted: list[str] = []
    attempt_records: list[dict[str, Any]] = []
    errors: list[str] = []
    primary_failure = "model_unavailable"
    primary_retry_after: int | None = None
    any_retryable = False

    for slot_id in ordered_ids:
        skip_reason = _slot_blocked_by_usage(slot_id, usage_snapshot)
        if skip_reason is not None:
            skip_rec = {"model_id": slot_id, "status": "skipped", "detail": skip_reason}
            attempt_records.append(skip_rec)
            errors.append(skip_reason)
            _notify_attempt(on_attempt, skip_rec)
            continue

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
            secret_ref_override=secret_refs.get(slot_id),
            system_instruction=system_instruction,
        )
        if response is not None:
            ok_rec = {
                "model_id": slot_id,
                "status": "succeeded",
                "input_tokens": response.input_tokens,
                "output_tokens": response.output_tokens,
                "estimated_cost_usd": response.estimated_cost_usd,
                "latency_ms": response.latency_ms,
            }
            attempt_records.append(ok_rec)
            _notify_attempt(on_attempt, ok_rec)
            if on_response is not None:
                on_response(response)
            metrics = _build_fallback_metrics(
                model_id=slot_id,
                response=response,
                attempted=attempted,
                attempt_records=attempt_records,
                delegation_tier=_optional_clean_str(models_by_id[slot_id].get("delegation_tier")),
            )
            return dict(response.delta), metrics

        assert failure is not None
        fid, retryable, detail, retry_after = failure
        if not errors or fid == "rate_limit_exceeded":
            primary_failure = fid
            primary_retry_after = retry_after
        any_retryable = any_retryable or retryable
        errors.append(detail)
        fail_rec = {
            "model_id": slot_id,
            "status": "failed",
            "failure_id": fid,
            "retryable": retryable,
            "retry_after_seconds": retry_after,
            "detail": detail,
        }
        attempt_records.append(fail_rec)
        _notify_attempt(on_attempt, fail_rec)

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
        retry_after_seconds=primary_retry_after,
        attempt_records=attempt_records,
    )


class _FallbackStepHandler:
    """Stateless-leaning fallback-chain callable with live usage binding and metrics."""

    def __init__(  # noqa: PLR0913
        self,
        ordered_ids: Sequence[str],
        models_by_id: Mapping[str, Mapping[str, Any]],
        adapters: ModelAdapter | Mapping[str, ModelAdapter],
        *,
        secret_resolver: SecretResolver | None,
        output_schema: Mapping[str, Any] | None,
        environment: str,
        upstreams: Mapping[str, str],
        endpoints: Mapping[str, str],
        secret_refs: Mapping[str, str],
        system_instruction: str | None,
        on_response: Callable[[ModelInvocationResponse], None] | None,
        on_attempt: Callable[[dict[str, Any]], None] | None,
        usage_snapshot_provider: Callable[[], Mapping[str, Any] | None] | None,
        usage_update_policy: Mapping[str, Any] | None,
        follow_routing_decision: bool = False,
    ) -> None:
        self._ordered_ids = tuple(ordered_ids)
        self._models_by_id = models_by_id
        self._adapters = adapters
        self._secret_resolver = secret_resolver
        self._output_schema = output_schema
        self._environment = environment
        self._upstreams = dict(upstreams)
        self._endpoints = dict(endpoints)
        self._secret_refs = dict(secret_refs)
        self._system_instruction = system_instruction
        self._on_response = on_response
        self._on_attempt = on_attempt
        self._usage_snapshot_provider = usage_snapshot_provider
        self._usage_update_policy = usage_update_policy
        self._follow_routing_decision = bool(follow_routing_decision)
        self._bound_usage_snapshot: Mapping[str, Any] | None = None
        self._bound_routing_decision: Mapping[str, Any] | None = None
        self.last_invocation_metrics: dict[str, Any] | None = None

    def bind_usage_snapshot(self, usage_snapshot: Mapping[str, Any] | None) -> None:
        """Bind an optional per-attempt ``usage_snapshot`` from a stateless harness caller."""
        self._bound_usage_snapshot = usage_snapshot

    def bind_routing_decision(self, routing_decision: Mapping[str, Any] | None) -> None:
        """Bind an optional per-step catalog ``routing_decision`` for multi-tier execution."""
        if not self._follow_routing_decision:
            return
        self._bound_routing_decision = (
            dict(routing_decision) if isinstance(routing_decision, Mapping) else None
        )

    def _active_ordered_ids(self) -> tuple[str, ...]:
        """Resolve candidate slot order from bound ``routing_decision`` or configured defaults."""
        if not self._follow_routing_decision or not isinstance(
            self._bound_routing_decision, Mapping
        ):
            return self._ordered_ids
        raw_chain = self._bound_routing_decision.get("fallback_chain_candidates")
        seeds: list[str] = []
        if isinstance(raw_chain, list):
            seeds = [
                str(item).strip() for item in raw_chain if isinstance(item, str) and item.strip()
            ]
        if not seeds:
            selected = _optional_clean_str(self._bound_routing_decision.get("selected_model_id"))
            if selected is not None:
                seeds = [selected]
        expanded = expand_catalog_fallback_chain(seeds, self._models_by_id)
        return tuple(expanded) if expanded else self._ordered_ids

    def _active_usage_snapshot(self) -> Mapping[str, Any] | None:
        """Resolve active ``usage_snapshot`` when live usage skipping is enabled by policy."""
        if not _usage_skip_enabled(self._usage_update_policy):
            return None
        if self._bound_usage_snapshot is not None:
            return self._bound_usage_snapshot
        if self._usage_snapshot_provider is not None:
            return self._usage_snapshot_provider()
        return None

    def __call__(self, projected_slice: dict[str, Any]) -> dict[str, Any]:
        self.last_invocation_metrics = None
        ordered_ids = self._active_ordered_ids()
        try:
            delta, metrics = _execute_fallback_chain(
                ordered_ids,
                self._models_by_id,
                projected_slice,
                adapters=self._adapters,
                secret_resolver=self._secret_resolver,
                output_schema=self._output_schema,
                environment=self._environment,
                upstreams=self._upstreams,
                endpoints=self._endpoints,
                secret_refs=self._secret_refs,
                system_instruction=self._system_instruction,
                on_response=self._on_response,
                on_attempt=self._on_attempt,
                usage_snapshot=self._active_usage_snapshot(),
            )
        except AdapterTransportError as exc:
            self.last_invocation_metrics = _build_fallback_metrics(
                model_id=exc.model_id,
                response=None,
                attempted=exc.attempted_models,
                attempt_records=exc.attempt_records,
            )
            raise
        self.last_invocation_metrics = metrics
        return delta


def build_fallback_step_handler(  # noqa: PLR0913
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    candidate_model_ids: Sequence[str],
    adapters: ModelAdapter | Mapping[str, ModelAdapter],
    *,
    secret_resolver: SecretResolver | None = None,
    output_schema: Mapping[str, Any] | None = None,
    environment: str = "local",
    upstream_model_overrides: Mapping[str, str] | None = None,
    endpoint_url_overrides: Mapping[str, str] | None = None,
    secret_ref_overrides: Mapping[str, str] | None = None,
    system_instruction: str | None = None,
    on_response: Callable[[ModelInvocationResponse], None] | None = None,
    on_attempt: Callable[[dict[str, Any]], None] | None = None,
    usage_snapshot_provider: Callable[[], Mapping[str, Any] | None] | None = None,
    usage_update_policy: Mapping[str, Any] | None = None,
    follow_routing_decision: bool = False,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Build a ``StepHandler`` walking catalog-declared ``fallback_chain`` slots dynamically."""
    models_by_id = _index_models_catalog(models_catalog)
    ordered_ids = expand_catalog_fallback_chain(candidate_model_ids, models_by_id)
    return _FallbackStepHandler(
        ordered_ids,
        models_by_id,
        adapters,
        secret_resolver=secret_resolver,
        output_schema=output_schema,
        environment=environment,
        upstreams=dict(upstream_model_overrides or {}),
        endpoints=dict(endpoint_url_overrides or {}),
        secret_refs=dict(secret_ref_overrides or {}),
        system_instruction=system_instruction,
        on_response=on_response,
        on_attempt=on_attempt,
        usage_snapshot_provider=usage_snapshot_provider,
        usage_update_policy=usage_update_policy,
        follow_routing_decision=follow_routing_decision,
    )


def build_routed_step_handler(  # noqa: PLR0913
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    adapters: ModelAdapter | Mapping[str, ModelAdapter],
    *,
    default_candidate_model_ids: Sequence[str] = (),
    secret_resolver: SecretResolver | None = None,
    output_schema: Mapping[str, Any] | None = None,
    environment: str = "local",
    upstream_model_overrides: Mapping[str, str] | None = None,
    endpoint_url_overrides: Mapping[str, str] | None = None,
    secret_ref_overrides: Mapping[str, str] | None = None,
    system_instruction: str | None = None,
    on_response: Callable[[ModelInvocationResponse], None] | None = None,
    on_attempt: Callable[[dict[str, Any]], None] | None = None,
    usage_snapshot_provider: Callable[[], Mapping[str, Any] | None] | None = None,
    usage_update_policy: Mapping[str, Any] | None = None,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Build a routing-aware ``StepHandler`` consuming per-step catalog routing decisions."""
    models_by_id = _index_models_catalog(models_catalog)
    seeds = list(default_candidate_model_ids) if default_candidate_model_ids else list(models_by_id)
    return build_fallback_step_handler(
        models_by_id,
        seeds,
        adapters,
        secret_resolver=secret_resolver,
        output_schema=output_schema,
        environment=environment,
        upstream_model_overrides=upstream_model_overrides,
        endpoint_url_overrides=endpoint_url_overrides,
        secret_ref_overrides=secret_ref_overrides,
        system_instruction=system_instruction,
        on_response=on_response,
        on_attempt=on_attempt,
        usage_snapshot_provider=usage_snapshot_provider,
        usage_update_policy=usage_update_policy,
        follow_routing_decision=True,
    )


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


def _index_secret_catalog_entries(
    secrets_catalog: Mapping[str, Any] | None,
) -> dict[str, Mapping[str, Any]]:
    """Index ``catalogs/secrets.json`` adapter entries by ``id``."""
    if not isinstance(secrets_catalog, Mapping):
        return {}
    raw_adapters = secrets_catalog.get("adapters", [])
    if not isinstance(raw_adapters, list):
        return {}
    indexed: dict[str, Mapping[str, Any]] = {}
    for entry in raw_adapters:
        if isinstance(entry, Mapping):
            adapter_id = _optional_clean_str(entry.get("id"))
            if adapter_id is not None:
                indexed[adapter_id] = entry
    return indexed


class EnvSecretResolver:
    """Ephemeral process-environment ``SecretResolver`` keeping raw keys strictly outside Git.

    Maps ``secret://<adapter_id>/<scope>/<key_name>`` deterministically to
    ``<env_prefix><SCOPE>_<KEY_NAME>`` using an injectable ``env_getter`` so callers
    can verify guided setup and resolve credentials at the outbound adapter edge.
    """

    def __init__(
        self,
        *,
        adapter_id: str = "local_env",
        env_prefix: str = DEFAULT_ENV_SECRET_PREFIX,
        allowed_environments: Collection[str] = ("local", "cloud_computer", "github"),
        env_getter: Callable[[str], str | None] | None = None,
    ) -> None:
        cleaned = adapter_id.strip()
        if not cleaned:
            raise ValueError("adapter_id must be a non-blank string")
        self._adapter_id = cleaned
        self._env_prefix = env_prefix.strip() or DEFAULT_ENV_SECRET_PREFIX
        self._allowed_environments = frozenset(
            str(item).strip() for item in allowed_environments if str(item).strip()
        )
        self._env_getter: Callable[[str], str | None] = (
            os.environ.get if env_getter is None else env_getter
        )

    @property
    def adapter_id(self) -> str:
        """Cataloged secret adapter identifier (default ``local_env``)."""
        return self._adapter_id

    def supports_environment(self, environment: str) -> bool:
        """Return True when ``environment`` is authorized for this environment resolver."""
        return environment.strip() in self._allowed_environments

    def expected_env_var(self, secret_ref: str) -> str:
        """Return the canonical uppercase environment variable name for ``secret_ref``."""
        parsed = parse_secret_ref(secret_ref)
        scope_tok = _ENV_TOKEN_SANITIZE_RE.sub("_", parsed.scope).strip("_").upper()
        key_tok = _ENV_TOKEN_SANITIZE_RE.sub("_", parsed.key_name).strip("_").upper()
        return f"{self._env_prefix}{scope_tok}_{key_tok}"

    def resolve(self, secret_ref: str, *, environment: str = "local") -> SecretValue:
        """Resolve ``secret_ref`` from ephemeral process environment into a redacting wrapper."""
        parsed = parse_secret_ref(secret_ref)
        if parsed.adapter_id != self._adapter_id:
            raise PermissionError(
                f"secret_ref adapter {parsed.adapter_id!r} differs from resolver "
                f"{self._adapter_id!r}"
            )
        if not self.supports_environment(environment):
            raise PermissionError(
                f"secret resolver {self._adapter_id!r} excludes environment {environment!r}"
            )
        env_var = self.expected_env_var(parsed.raw_ref)
        raw_val = self._env_getter(env_var)
        if not isinstance(raw_val, str) or not raw_val.strip():
            raise KeyError(
                f"ephemeral environment variable {env_var!r} is unset for {parsed.raw_ref}"
            )
        return SecretValue(raw_val.strip(), ref=parsed.raw_ref)


@dataclass(frozen=True)
class SecretSetupCheckResult:
    """Redacted guided setup validation result for a ``secret://`` reference."""

    ready: bool
    secret_ref: str | None
    adapter_id: str | None
    environment: str
    resolved: bool
    errors: tuple[str, ...] = ()
    setup_steps: tuple[str, ...] = ()
    guidance: str = ""


def build_guided_secret_ref(
    adapter_id: str,
    scope: str,
    key_name: str,
    *,
    secrets_catalog: Mapping[str, Any] | None = None,
) -> str:
    """Construct and validate a canonical opaque ``secret://`` URI against ``secrets.json``."""
    candidate = f"{SECRET_REF_SCHEME}{adapter_id.strip()}/{scope.strip()}/{key_name.strip()}"
    parsed = parse_secret_ref(candidate)
    catalog_entries = _index_secret_catalog_entries(secrets_catalog)
    if catalog_entries and parsed.adapter_id not in catalog_entries:
        raise ValueError(f"secret adapter {parsed.adapter_id!r} absent from catalogs/secrets.json")
    return parsed.raw_ref


def _read_optional_json_dict(path: Path) -> Mapping[str, Any] | None:
    """Read an optional UTF-8 JSON object from disk, returning None when absent or malformed."""
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, Mapping) else None


def _extract_catalog_list(
    source: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    collection_key: str,
    catalog_path: Path,
) -> list[Mapping[str, Any]]:
    """Resolve an optional mapping, sequence, or disk JSON catalog into entry mappings."""
    resolved = _read_optional_json_dict(catalog_path) if source is None else source
    if resolved is None:
        return []
    raw_items = (
        resolved.get(collection_key, []) if isinstance(resolved, Mapping) else list(resolved)
    )
    if not isinstance(raw_items, list):
        return []
    return [item for item in raw_items if isinstance(item, Mapping)]


def load_model_capabilities_map(
    model_capabilities: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    *,
    catalog_path: Path = DEFAULT_MODEL_CAPABILITIES_CATALOG_PATH,
) -> dict[str, dict[str, Any]]:
    """Index normalized capability labels by ``model_id`` from a mapping, list, or disk catalog."""
    indexed: dict[str, dict[str, Any]] = {}
    for item in _extract_catalog_list(model_capabilities, "model_capabilities", catalog_path):
        mid = str(item.get("model_id", "")).strip()
        labels = {key: item[key] for key in _CAPABILITY_LABEL_KEYS if key in item}
        if mid and labels:
            indexed[mid] = labels
    return indexed


def load_onboarding_profiles_map(
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    *,
    catalog_path: Path = DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH,
) -> dict[tuple[str, str], Mapping[str, Any]]:
    """Index centralized onboarding profiles by ``(entity_catalog, entity_id)``."""
    indexed: dict[tuple[str, str], Mapping[str, Any]] = {}
    for item in _extract_catalog_list(onboarding_profiles, "profiles", catalog_path):
        cat = str(item.get("entity_catalog", "")).strip()
        eid = str(item.get("entity_id", "")).strip()
        if cat and eid:
            indexed[(cat, eid)] = item
    return indexed


def _extract_catalog_setup_steps(
    catalog_entry: Mapping[str, Any] | None,
    *,
    adapter_id: str | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
) -> tuple[str, ...]:
    """Extract affirmative setup steps from centralized profiles or a legacy inline entry."""
    guidance: Mapping[str, Any] | None = None
    if isinstance(catalog_entry, Mapping):
        raw_inline = catalog_entry.get("onboarding_guidance")
        if isinstance(raw_inline, Mapping):
            guidance = raw_inline
    resolved_id = (
        adapter_id.strip()
        if isinstance(adapter_id, str) and adapter_id.strip()
        else (
            str(catalog_entry.get("id", "")).strip() if isinstance(catalog_entry, Mapping) else ""
        )
    )
    if guidance is None and resolved_id:
        profiles = load_onboarding_profiles_map(onboarding_profiles)
        guidance = profiles.get(("secrets.json", resolved_id))
    if not isinstance(guidance, Mapping):
        return ()
    raw_steps = guidance.get("setup_steps", [])
    if not isinstance(raw_steps, list):
        return ()
    return tuple(str(step).strip() for step in raw_steps if isinstance(step, str) and step.strip())


def _check_resolver_for_secret_ref(
    parsed: ParsedSecretRef,
    secret_resolver: SecretResolver | None,
    environment: str,
) -> str | None:
    """Return a redacted readiness issue when ``secret_resolver`` cannot serve ``parsed``."""
    if secret_resolver is None:
        return f"secret_resolver unconfigured for {parsed.raw_ref}"
    check_fn = getattr(secret_resolver, "check_secret_ref", None)
    if callable(check_fn):
        raw_issue = check_fn(parsed.raw_ref, environment=environment)
        return str(raw_issue) if raw_issue else None
    if secret_resolver.adapter_id != parsed.adapter_id:
        return (
            f"secret_resolver adapter_id {secret_resolver.adapter_id!r} differs from "
            f"secret_ref adapter {parsed.adapter_id!r}"
        )
    if not secret_resolver.supports_environment(environment):
        return f"secret_resolver excludes environment {environment!r}"
    return None


def _lookup_hint_for_resolver(
    parsed: ParsedSecretRef,
    secret_resolver: SecretResolver,
) -> str | None:
    """Return a redacted non-secret lookup hint for ``parsed`` from a resolver or registry."""
    get_fn = getattr(secret_resolver, "get_resolver", None)
    target = get_fn(parsed.adapter_id) if callable(get_fn) else secret_resolver
    if target is None:
        return None
    env_fn = getattr(target, "expected_env_var", None)
    if callable(env_fn):
        return f"export {env_fn(parsed.raw_ref)} outside Git"
    item_fn = getattr(target, "expected_item_name", None)
    if callable(item_fn):
        return f"store Bitwarden item {item_fn(parsed.raw_ref)!r} and unlock bw"
    kr_fn = getattr(target, "expected_service_and_account", None)
    if callable(kr_fn):
        service, account = kr_fn(parsed.raw_ref)
        return f"save OS keyring entry ({service!r}, {account!r}) outside Git"
    return None


def _probe_secret_resolution(
    parsed: ParsedSecretRef,
    secret_resolver: SecretResolver,
    environment: str,
) -> tuple[bool, str | None]:
    """Probe secret resolution without ever returning or logging the raw credential."""
    try:
        resolved_val = secret_resolver.resolve(parsed.raw_ref, environment=environment)
    except (KeyError, PermissionError, ValueError, OSError) as exc:
        hint = _lookup_hint_for_resolver(parsed, secret_resolver)
        if hint is not None:
            return False, f"credential absent or locked ({type(exc).__name__}): {hint}"
        return False, f"secret resolution incomplete ({type(exc).__name__}): {parsed.raw_ref}"
    return isinstance(resolved_val, SecretValue), None


def _check_catalog_adapter_for_env(
    parsed: ParsedSecretRef,
    catalog_entries: Mapping[str, Mapping[str, Any]],
    environment: str,
) -> tuple[Mapping[str, Any] | None, list[str]]:
    """Verify ``parsed.adapter_id`` exists in ``catalog_entries`` and permits ``environment``."""
    entry = catalog_entries.get(parsed.adapter_id)
    if not catalog_entries:
        return None, []
    if entry is None:
        return None, [f"secret adapter {parsed.adapter_id!r} absent from catalogs/secrets.json"]
    allowed = entry.get("allowed_environments", [])
    if isinstance(allowed, list) and allowed and environment not in allowed:
        return entry, [f"secret adapter {parsed.adapter_id!r} excludes environment {environment!r}"]
    return entry, []


def validate_secret_ref_setup(  # noqa: PLR0913
    secret_ref: str | None,
    *,
    secrets_catalog: Mapping[str, Any] | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    secret_resolver: SecretResolver | None = None,
    environment: str = "local",
    probe_resolve: bool = False,
) -> SecretSetupCheckResult:
    """Validate guided ``secret://`` setup and optional dry-run resolution with full redaction."""
    if secret_ref is None:
        return SecretSetupCheckResult(
            ready=True,
            secret_ref=None,
            adapter_id=None,
            environment=environment,
            resolved=False,
            guidance="Local unauthenticated slot requires zero external credentials.",
        )
    try:
        parsed = parse_secret_ref(secret_ref)
    except ValueError:
        return SecretSetupCheckResult(
            ready=False,
            secret_ref=REDACTED_SECRET_PLACEHOLDER,
            adapter_id=None,
            environment=environment,
            resolved=False,
            errors=(
                "secret_ref requires canonical 'secret://<adapter_id>/<scope>/<key_name>' URI "
                "syntax; keep raw credentials strictly in an external store outside Git",
            ),
            guidance=(
                "Replace raw keys or malformed strings with a logical secret:// URI from "
                "catalogs/secrets.json and store the credential strictly outside Git."
            ),
        )

    catalog_entries = _index_secret_catalog_entries(secrets_catalog)
    adapter_entry, errors = _check_catalog_adapter_for_env(parsed, catalog_entries, environment)
    setup_steps = _extract_catalog_setup_steps(
        adapter_entry,
        adapter_id=parsed.adapter_id,
        onboarding_profiles=onboarding_profiles,
    )
    resolver_issue = _check_resolver_for_secret_ref(parsed, secret_resolver, environment)
    if resolver_issue is not None:
        errors.append(resolver_issue)

    resolved = False
    if probe_resolve and not errors and secret_resolver is not None:
        resolved, probe_err = _probe_secret_resolution(parsed, secret_resolver, environment)
        if probe_err is not None:
            errors.append(probe_err)

    guidance = (
        f"Secret reference {parsed.raw_ref} validated cleanly for environment {environment!r}."
        if not errors
        else f"Complete external secret setup for {parsed.raw_ref}: {'; '.join(errors)}."
    )
    return SecretSetupCheckResult(
        ready=not errors,
        secret_ref=parsed.raw_ref,
        adapter_id=parsed.adapter_id,
        environment=environment,
        resolved=resolved,
        errors=tuple(errors),
        setup_steps=setup_steps,
        guidance=guidance,
    )


def _evaluate_single_slot_onboarding(  # noqa: PLR0913
    slot: Mapping[str, Any],
    *,
    models_by_id: Mapping[str, Mapping[str, Any]],
    adapters: ModelAdapter | Mapping[str, ModelAdapter],
    secret_resolver: SecretResolver | None,
    secrets_catalog: Mapping[str, Any] | None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    environment: str,
    probe_secrets: bool,
) -> dict[str, Any]:
    """Evaluate transport, secret, and fallback readiness for one model slot."""
    slot_id = str(slot.get("model_id", "")).strip() or "<missing_model_id>"
    adapter_type = str(slot.get("adapter_type", "")).strip()
    adapter = _resolve_adapter_for_slot(adapters, adapter_type)
    errors: list[str] = []
    if adapter is None:
        errors.append(f"matching adapter unconfigured for adapter_type {adapter_type!r}")
    else:
        errors.extend(
            adapter.check_readiness(slot, secret_resolver=secret_resolver, environment=environment)
        )
    secret_check = validate_secret_ref_setup(
        _optional_clean_str(slot.get("secret_ref")),
        secrets_catalog=secrets_catalog,
        onboarding_profiles=onboarding_profiles,
        secret_resolver=secret_resolver,
        environment=environment,
        probe_resolve=probe_secrets,
    )
    if not secret_check.ready:
        for err in secret_check.errors:
            if err not in errors:
                errors.append(err)
    fallbacks = expand_catalog_fallback_chain([slot_id], models_by_id)
    return {
        "model_id": slot_id,
        "adapter_type": adapter_type,
        "delegation_tier": _optional_clean_str(slot.get("delegation_tier")),
        "ready": not errors,
        "secret_ready": secret_check.ready,
        "secret_resolved": secret_check.resolved,
        "fallback_chain_expanded": fallbacks,
        "errors": errors,
        "setup_steps": list(secret_check.setup_steps),
        "guidance": secret_check.guidance,
    }


def validate_model_onboarding_bundle(  # noqa: PLR0913
    model_entries: Sequence[Mapping[str, Any]],
    *,
    adapters: ModelAdapter | Mapping[str, ModelAdapter],
    secret_resolver: SecretResolver | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    environment: str = "local",
    probe_secrets: bool = False,
    endpoint_url_overrides: Mapping[str, str] | None = None,
    upstream_model_overrides: Mapping[str, str] | None = None,
    secret_ref_overrides: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Validate onboarding readiness across multiple local and cloud model slots in one pass."""
    ep_map = dict(endpoint_url_overrides or {})
    up_map = dict(upstream_model_overrides or {})
    sec_map = dict(secret_ref_overrides or {})
    effective_entries = [
        _apply_slot_overrides(
            entry,
            endpoint_override=ep_map.get(str(entry.get("model_id", "")).strip()),
            upstream_override=up_map.get(str(entry.get("model_id", "")).strip()),
            secret_ref_override=sec_map.get(str(entry.get("model_id", "")).strip()),
        )
        for entry in model_entries
    ]
    models_by_id = _index_models_catalog(effective_entries)
    slots: list[dict[str, Any]] = []
    ready_slots: list[str] = []
    pending_slots: list[str] = []
    for entry in effective_entries:
        report = _evaluate_single_slot_onboarding(
            entry,
            models_by_id=models_by_id,
            adapters=adapters,
            secret_resolver=secret_resolver,
            secrets_catalog=secrets_catalog,
            onboarding_profiles=onboarding_profiles,
            environment=environment,
            probe_secrets=probe_secrets,
        )
        slots.append(report)
        if report["ready"]:
            ready_slots.append(report["model_id"])
        else:
            pending_slots.append(report["model_id"])
    return {
        "status": "ready" if (slots and not pending_slots) else "partial_or_blocked",
        "ready_slots": ready_slots,
        "pending_slots": pending_slots,
        "slots": slots,
    }
