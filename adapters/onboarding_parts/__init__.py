"""Focused guided-onboarding helpers re-exported by ``adapters.onboarding``."""

from .discovery import (
    build_live_usage_snapshot,
    discover_local_runtime_models,
    run_runtime_doctor,
)
from .guide import build_non_technical_onboarding_guide
from .model_health import (
    format_model_health_summary,
    maintain_model_slots,
)
from .ollama import assess_ollama_readiness, build_end_user_setup_walkthrough
from .provider_discovery import discover_cloud_provider_models, format_provider_discovery_line
from .setup_wizard import run_guided_setup
from .slots import list_model_slots_by_capability, resolve_model_slot_profile
from .verification import (
    build_live_execution_handler,
    verify_guided_model_onboarding,
    verify_guided_secret_onboarding,
)

__all__ = [
    "assess_ollama_readiness",
    "build_end_user_setup_walkthrough",
    "build_live_execution_handler",
    "build_live_usage_snapshot",
    "build_non_technical_onboarding_guide",
    "discover_cloud_provider_models",
    "discover_local_runtime_models",
    "format_model_health_summary",
    "format_provider_discovery_line",
    "maintain_model_slots",
    "list_model_slots_by_capability",
    "resolve_model_slot_profile",
    "run_guided_setup",
    "run_runtime_doctor",
    "verify_guided_model_onboarding",
    "verify_guided_secret_onboarding",
]
