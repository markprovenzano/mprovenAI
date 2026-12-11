"""Focused guided-onboarding helpers re-exported by ``adapters.onboarding``."""

from .guide import build_non_technical_onboarding_guide
from .ollama import assess_ollama_readiness, build_end_user_setup_walkthrough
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
    "build_non_technical_onboarding_guide",
    "list_model_slots_by_capability",
    "resolve_model_slot_profile",
    "verify_guided_model_onboarding",
    "verify_guided_secret_onboarding",
]
