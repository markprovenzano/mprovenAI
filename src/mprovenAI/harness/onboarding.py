"""Catalog-driven guided onboarding preset loader, renderer, and validator.

Turns plain-English user or small-local-model inputs plus declarative presets from
``catalogs/onboarding_presets.json`` into schema-validated ``catalog_entry_onboarding``
records and scoped verification plans while keeping raw secrets strictly outside Git,
catalogs, diagnostics, and logs.

Focused helpers live under ``mprovenAI.harness.onboarding_engine`` and stay re-exported here.
"""

from mprovenAI.harness.onboarding_engine import (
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
    draft_planned_candidate_batch,
    get_onboarding_preset,
    list_onboarding_presets,
    load_onboarding_presets_catalog,
    render_onboarding_record_from_preset,
    validate_guided_onboarding_submission,
    validate_onboarding_presets_catalog,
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
