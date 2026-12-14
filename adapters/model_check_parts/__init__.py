"""Focused model-check helpers re-exported by ``adapters.model_check``."""

from .checker import run_drafter_and_checker
from .cli import main
from .constants import (
    DEFAULT_HARNESSES_CATALOG_PATH,
    DEFAULT_MODELS_CATALOG_PATH,
    DEFAULT_ROLE_SYSTEM_INSTRUCTIONS,
    DEFAULT_ROUTERS_CATALOG_PATH,
    DEFAULT_SECRETS_CATALOG_PATH,
    MAX_MODEL_CHECK_OUTPUT_CHARS,
)
from .evaluation import (
    build_metrics_rollup,
    classify_checker_agreement,
    evaluate_drafter_checker_gates,
)
from .feedback_routing import (
    DEFAULT_ROUTING_FEEDBACK_PATH,
    load_routing_feedback,
    rank_candidates_with_feedback,
)
from .gate_loop import run_drafter_checker_gate_loop
from .reports import format_doctor_summary, format_model_check_summary
from .runner import run_model_check
from .slot_resolution import resolve_drafter_and_checker_slots
from .telemetry_log import append_trajectory_jsonl
from .verdict import (
    AUDIT_VERDICT_CHECKER_PROMPT,
    AUDIT_VERDICT_SCHEMA_PATH,
    AUDIT_VERDICT_SYSTEM_INSTRUCTION,
    classify_audit_verdict,
    load_audit_verdict_schema,
    looks_like_audit_verdict,
    validate_audit_verdict,
)

__all__ = [
    "AUDIT_VERDICT_CHECKER_PROMPT",
    "AUDIT_VERDICT_SCHEMA_PATH",
    "AUDIT_VERDICT_SYSTEM_INSTRUCTION",
    "DEFAULT_HARNESSES_CATALOG_PATH",
    "DEFAULT_MODELS_CATALOG_PATH",
    "DEFAULT_ROLE_SYSTEM_INSTRUCTIONS",
    "DEFAULT_ROUTERS_CATALOG_PATH",
    "DEFAULT_ROUTING_FEEDBACK_PATH",
    "DEFAULT_SECRETS_CATALOG_PATH",
    "MAX_MODEL_CHECK_OUTPUT_CHARS",
    "append_trajectory_jsonl",
    "build_metrics_rollup",
    "classify_audit_verdict",
    "classify_checker_agreement",
    "evaluate_drafter_checker_gates",
    "format_doctor_summary",
    "format_model_check_summary",
    "load_audit_verdict_schema",
    "load_routing_feedback",
    "looks_like_audit_verdict",
    "main",
    "rank_candidates_with_feedback",
    "resolve_drafter_and_checker_slots",
    "run_drafter_and_checker",
    "run_drafter_checker_gate_loop",
    "run_model_check",
    "validate_audit_verdict",
]
