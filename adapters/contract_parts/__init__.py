"""Focused adapter-contract helpers re-exported by ``adapters.contracts``."""

from .catalog_maps import (
    DEFAULT_MODEL_CAPABILITIES_CATALOG_PATH,
    DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH,
    load_model_capabilities_map,
    load_onboarding_profiles_map,
)
from .fallback_handler import build_fallback_step_handler, build_routed_step_handler
from .namespace import register_contract_default as _register_contract_default
from .onboarding_bundle import validate_model_onboarding_bundle
from .requests import build_model_request_from_catalog, expand_catalog_fallback_chain
from .secret_setup import (
    SecretSetupCheckResult,
    build_guided_secret_ref,
    validate_secret_ref_setup,
)
from .secrets import EnvSecretResolver, SecretResolverRegistry
from .step_handler import build_step_handler_from_adapter
from .telemetry import build_roadblock_callback, build_telemetry_callback
from .types import (
    DEFAULT_ENV_SECRET_PREFIX,
    REDACTED_SECRET_PLACEHOLDER,
    SECRET_REF_PATTERN,
    SECRET_REF_SCHEME,
    AdapterTransportError,
    ModelAdapter,
    ModelInvocationRequest,
    ModelInvocationResponse,
    ParsedSecretRef,
    SecretResolver,
    SecretValue,
    TelemetryExporter,
    TelemetryExportResult,
    is_valid_secret_ref,
    parse_secret_ref,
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

for _name, _obj in (
    ("build_fallback_step_handler", build_fallback_step_handler),
    ("build_model_request_from_catalog", build_model_request_from_catalog),
    ("expand_catalog_fallback_chain", expand_catalog_fallback_chain),
    ("load_onboarding_profiles_map", load_onboarding_profiles_map),
    ("parse_secret_ref", parse_secret_ref),
    ("validate_secret_ref_setup", validate_secret_ref_setup),
):
    _register_contract_default(_name, _obj)
