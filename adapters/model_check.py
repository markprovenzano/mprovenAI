"""Lightweight inspectable model-check CLI and helper for drafter vs. mismatch-checker runs.

Lives strictly under ``adapters/`` outside ``src/mprovenAI/`` and operates read-only over
``catalogs/models.json``, ``catalogs/routers.json``, and ``catalogs/secrets.json`` with zero
mutations to active catalogs or external staging stores. Sends prompts to any cataloged model
slot, prints or saves a redacted structured JSON report, supports side-by-side drafter + checker
runs, and exposes the unified Drafter-Checker-Gate loop emitting agreement, cost, latency, and
RL trajectory telemetry.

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
    AUDIT_VERDICT_CHECKER_PROMPT,
    AUDIT_VERDICT_SCHEMA_PATH,
    AUDIT_VERDICT_SYSTEM_INSTRUCTION,
    DEFAULT_HARNESSES_CATALOG_PATH,
    DEFAULT_MODELS_CATALOG_PATH,
    DEFAULT_ROLE_SYSTEM_INSTRUCTIONS,
    DEFAULT_ROUTERS_CATALOG_PATH,
    DEFAULT_ROUTING_FEEDBACK_PATH,
    DEFAULT_SECRETS_CATALOG_PATH,
    MAX_MODEL_CHECK_OUTPUT_CHARS,
    append_trajectory_jsonl,
    build_metrics_rollup,
    classify_audit_verdict,
    classify_checker_agreement,
    evaluate_drafter_checker_gates,
    format_doctor_summary,
    format_model_check_summary,
    load_audit_verdict_schema,
    load_routing_feedback,
    looks_like_audit_verdict,
    main,
    rank_candidates_with_feedback,
    resolve_drafter_and_checker_slots,
    run_drafter_and_checker,
    run_drafter_checker_gate_loop,
    run_model_check,
    validate_audit_verdict,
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
    "AUDIT_VERDICT_CHECKER_PROMPT",
    "AUDIT_VERDICT_SCHEMA_PATH",
    "AUDIT_VERDICT_SYSTEM_INSTRUCTION",
    "DEFAULT_HARNESSES_CATALOG_PATH",
    "DEFAULT_MODEL_CAPABILITIES_CATALOG_PATH",
    "DEFAULT_MODELS_CATALOG_PATH",
    "DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH",
    "DEFAULT_ROLE_SYSTEM_INSTRUCTIONS",
    "DEFAULT_ROUTERS_CATALOG_PATH",
    "DEFAULT_ROUTING_FEEDBACK_PATH",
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
    "append_trajectory_jsonl",
    "build_default_secret_resolver_registry",
    "build_metrics_rollup",
    "build_model_request_from_catalog",
    "classify_audit_verdict",
    "classify_checker_agreement",
    "classify_http_status_error",
    "evaluate_drafter_checker_gates",
    "format_doctor_summary",
    "format_model_check_summary",
    "json",
    "list_model_slots_by_capability",
    "load_audit_verdict_schema",
    "load_routing_feedback",
    "looks_like_audit_verdict",
    "main",
    "rank_candidates_with_feedback",
    "resolve_drafter_and_checker_slots",
    "resolve_model_slot_profile",
    "run_drafter_and_checker",
    "run_drafter_checker_gate_loop",
    "run_model_check",
    "urllib_http_transport",
    "validate_audit_verdict",
]

if __name__ == "__main__":
    raise SystemExit(main())
