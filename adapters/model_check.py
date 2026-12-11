"""Lightweight inspectable model-check CLI and helper for drafter vs. mismatch-checker runs.

Lives strictly under ``adapters/`` outside ``src/mprovenAI/`` and operates read-only over
``catalogs/models.json`` and ``catalogs/secrets.json`` with zero mutations to active catalogs
or external staging stores. Sends a prompt and optional input text to any cataloged model
slot (local Ollama, NVIDIA NIM, Groq, or other OpenAI-compatible slots), prints or saves
a redacted structured JSON report, and supports optional side-by-side drafter + checker runs.

Focused helpers live under ``adapters/model_check_parts`` and stay re-exported here.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.contracts import (
    DEFAULT_MODEL_CAPABILITIES_CATALOG_PATH,
    DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH,
    REDACTED_SECRET_PLACEHOLDER,
    AdapterTransportError,
    ModelInvocationRequest,
    SecretResolver,
    build_model_request_from_catalog,
)
from adapters.model_check_parts import (
    DEFAULT_MODELS_CATALOG_PATH,
    DEFAULT_ROLE_SYSTEM_INSTRUCTIONS,
    DEFAULT_SECRETS_CATALOG_PATH,
    MAX_MODEL_CHECK_OUTPUT_CHARS,
    main,
    run_drafter_and_checker,
    run_model_check,
)
from adapters.onboarding import (
    list_model_slots_by_capability,
    resolve_model_slot_profile,
)
from adapters.secrets import build_default_secret_resolver_registry
from adapters.transport import (
    _SECRET_LIKE_RE,
    HTTP_OK_MAX,
    HTTP_OK_MIN,
    TOKENS_PER_MILLION,
    GenericCatalogModelAdapter,
    HttpProbeCallable,
    HttpTransportCallable,
    _extract_content_and_usage,
    _redact_raw_excerpt,
    _strip_json_fence,
    classify_http_status_error,
    urllib_http_transport,
)

__all__ = [
    "DEFAULT_MODEL_CAPABILITIES_CATALOG_PATH",
    "DEFAULT_MODELS_CATALOG_PATH",
    "DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH",
    "DEFAULT_ROLE_SYSTEM_INSTRUCTIONS",
    "DEFAULT_SECRETS_CATALOG_PATH",
    "HTTP_OK_MAX",
    "HTTP_OK_MIN",
    "MAX_MODEL_CHECK_OUTPUT_CHARS",
    "REDACTED_SECRET_PLACEHOLDER",
    "TOKENS_PER_MILLION",
    "AdapterTransportError",
    "Any",
    "GenericCatalogModelAdapter",
    "HttpProbeCallable",
    "HttpTransportCallable",
    "Mapping",
    "ModelInvocationRequest",
    "Path",
    "SecretResolver",
    "Sequence",
    "_SECRET_LIKE_RE",
    "_extract_content_and_usage",
    "_redact_raw_excerpt",
    "_strip_json_fence",
    "argparse",
    "build_default_secret_resolver_registry",
    "build_model_request_from_catalog",
    "classify_http_status_error",
    "json",
    "list_model_slots_by_capability",
    "main",
    "resolve_model_slot_profile",
    "run_drafter_and_checker",
    "run_model_check",
    "urllib_http_transport",
]

if __name__ == "__main__":
    raise SystemExit(main())
