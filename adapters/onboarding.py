"""Isolated edge-side guided onboarding, Ollama readiness prompting, and verification helpers.

Lives strictly outside ``src/mprovenAI/`` under ``adapters/`` so core harness and pure
projection modules retain zero adapter imports. Combines declarative onboarding presets,
``catalogs/models.json``, and ``catalogs/secrets.json`` with ``GenericCatalogModelAdapter``
and multi-backend ``SecretResolver`` implementations to provide plain-English setup
walkthroughs, explicit Ollama availability prompting, and redacted readiness checks.

Focused helpers live under ``adapters/onboarding_parts`` and stay re-exported here.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from adapters.contracts import (
    REDACTED_SECRET_PLACEHOLDER,
    ModelInvocationResponse,
    SecretResolver,
    build_guided_secret_ref,
    build_routed_step_handler,
    load_model_capabilities_map,
    load_onboarding_profiles_map,
    validate_secret_ref_setup,
)
from adapters.onboarding_parts import (
    assess_ollama_readiness,
    build_end_user_setup_walkthrough,
    build_live_execution_handler,
    build_live_usage_snapshot,
    build_non_technical_onboarding_guide,
    discover_cloud_provider_models,
    discover_local_runtime_models,
    format_model_health_summary,
    format_provider_discovery_line,
    list_model_slots_by_capability,
    maintain_model_slots,
    resolve_model_slot_profile,
    run_guided_setup,
    run_runtime_doctor,
    verify_guided_model_onboarding,
    verify_guided_secret_onboarding,
)
from adapters.secrets import (
    build_default_secret_resolver_registry,
    list_secret_backend_options,
)
from adapters.transport import (
    GenericCatalogModelAdapter,
    HttpProbeCallable,
    HttpTransportCallable,
)

__all__ = [
    "REDACTED_SECRET_PLACEHOLDER",
    "Any",
    "Callable",
    "GenericCatalogModelAdapter",
    "HttpProbeCallable",
    "HttpTransportCallable",
    "Mapping",
    "ModelInvocationResponse",
    "SecretResolver",
    "Sequence",
    "assess_ollama_readiness",
    "build_default_secret_resolver_registry",
    "build_end_user_setup_walkthrough",
    "build_guided_secret_ref",
    "build_live_execution_handler",
    "build_live_usage_snapshot",
    "build_non_technical_onboarding_guide",
    "build_routed_step_handler",
    "discover_cloud_provider_models",
    "discover_local_runtime_models",
    "format_model_health_summary",
    "format_provider_discovery_line",
    "list_model_slots_by_capability",
    "maintain_model_slots",
    "list_secret_backend_options",
    "load_model_capabilities_map",
    "load_onboarding_profiles_map",
    "resolve_model_slot_profile",
    "run_guided_setup",
    "run_runtime_doctor",
    "validate_secret_ref_setup",
    "verify_guided_model_onboarding",
    "verify_guided_secret_onboarding",
]
