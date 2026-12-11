"""Focused onboarding helpers re-exported by ``mprovenAI.harness.onboarding``."""

from mprovenAI.harness.onboarding_engine.presets import (
    get_onboarding_preset,
    list_onboarding_presets,
    load_onboarding_presets_catalog,
    validate_onboarding_presets_catalog,
)
from mprovenAI.harness.onboarding_engine.records import render_onboarding_record_from_preset
from mprovenAI.harness.onboarding_engine.submission import (
    draft_planned_candidate_batch,
    validate_guided_onboarding_submission,
)
from mprovenAI.harness.onboarding_engine.support import (
    GATES_CATALOG_PATH,
    MODEL_CAPABILITIES_CATALOG_PATH,
    MODEL_CAPABILITIES_SCHEMA_PATH,
    ONBOARDING_PRESETS_CATALOG_PATH,
    ONBOARDING_PRESETS_SCHEMA_PATH,
    ONBOARDING_PROFILES_CATALOG_PATH,
    ONBOARDING_PROFILES_SCHEMA_PATH,
    REDACTED_INPUT_PLACEHOLDER,
    SECRET_HELPER_FIELDS,
    SECRETS_CATALOG_PATH,
)

__all__ = [
    "GATES_CATALOG_PATH",
    "MODEL_CAPABILITIES_CATALOG_PATH",
    "MODEL_CAPABILITIES_SCHEMA_PATH",
    "ONBOARDING_PRESETS_CATALOG_PATH",
    "ONBOARDING_PRESETS_SCHEMA_PATH",
    "ONBOARDING_PROFILES_CATALOG_PATH",
    "ONBOARDING_PROFILES_SCHEMA_PATH",
    "REDACTED_INPUT_PLACEHOLDER",
    "SECRET_HELPER_FIELDS",
    "SECRETS_CATALOG_PATH",
    "draft_planned_candidate_batch",
    "get_onboarding_preset",
    "list_onboarding_presets",
    "load_onboarding_presets_catalog",
    "render_onboarding_record_from_preset",
    "validate_guided_onboarding_submission",
    "validate_onboarding_presets_catalog",
]
