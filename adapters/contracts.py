"""Isolated protocol contracts for model adapters, secret resolution, and telemetry export.

Lives strictly outside ``src/mprovenAI/`` so core harness and pure context projection
modules keep zero direct imports from external adapters or vendor SDKs. Callers compose
concrete implementations at the application edge via dependency-inverted callables
compatible with ``mprovenAI.harness.harness.run_step``.

Focused helpers live under ``adapters/contract_parts`` and stay re-exported here.
"""

import sys as _sys

from adapters.contract_parts import (
    DEFAULT_ENV_SECRET_PREFIX,
    DEFAULT_MODEL_CAPABILITIES_CATALOG_PATH,
    DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH,
    REDACTED_SECRET_PLACEHOLDER,
    SECRET_REF_PATTERN,
    SECRET_REF_SCHEME,
    AdapterTransportError,
    EnvSecretResolver,
    ModelAdapter,
    ModelInvocationRequest,
    ModelInvocationResponse,
    ParsedSecretRef,
    SecretResolver,
    SecretResolverRegistry,
    SecretSetupCheckResult,
    SecretValue,
    TelemetryExporter,
    TelemetryExportResult,
    build_fallback_step_handler,
    build_guided_secret_ref,
    build_model_request_from_catalog,
    build_roadblock_callback,
    build_routed_step_handler,
    build_step_handler_from_adapter,
    build_telemetry_callback,
    expand_catalog_fallback_chain,
    is_valid_secret_ref,
    load_model_capabilities_map,
    load_onboarding_profiles_map,
    parse_secret_ref,
    validate_model_onboarding_bundle,
    validate_secret_ref_setup,
)
from adapters.contract_parts.namespace import (
    bind_contracts_facade as _bind_contracts_facade,
)

__all__ = [
    "DEFAULT_ENV_SECRET_PREFIX",
    "DEFAULT_MODEL_CAPABILITIES_CATALOG_PATH",
    "DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH",
    "REDACTED_SECRET_PLACEHOLDER",
    "SECRET_REF_PATTERN",
    "SECRET_REF_SCHEME",
    "AdapterTransportError",
    "EnvSecretResolver",
    "ModelAdapter",
    "ModelInvocationRequest",
    "ModelInvocationResponse",
    "ParsedSecretRef",
    "SecretResolver",
    "SecretResolverRegistry",
    "SecretSetupCheckResult",
    "SecretValue",
    "TelemetryExportResult",
    "TelemetryExporter",
    "build_fallback_step_handler",
    "build_guided_secret_ref",
    "build_model_request_from_catalog",
    "build_roadblock_callback",
    "build_routed_step_handler",
    "build_step_handler_from_adapter",
    "build_telemetry_callback",
    "expand_catalog_fallback_chain",
    "is_valid_secret_ref",
    "load_model_capabilities_map",
    "load_onboarding_profiles_map",
    "parse_secret_ref",
    "validate_model_onboarding_bundle",
    "validate_secret_ref_setup",
]

_bind_contracts_facade(_sys.modules[__name__])
