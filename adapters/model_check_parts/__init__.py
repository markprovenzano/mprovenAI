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
from .gate_loop import run_drafter_checker_gate_loop
from .reports import format_doctor_summary
from .runner import run_model_check
from .slot_resolution import resolve_drafter_and_checker_slots

__all__ = [
    "DEFAULT_HARNESSES_CATALOG_PATH",
    "DEFAULT_MODELS_CATALOG_PATH",
    "DEFAULT_ROLE_SYSTEM_INSTRUCTIONS",
    "DEFAULT_ROUTERS_CATALOG_PATH",
    "DEFAULT_SECRETS_CATALOG_PATH",
    "MAX_MODEL_CHECK_OUTPUT_CHARS",
    "build_metrics_rollup",
    "classify_checker_agreement",
    "evaluate_drafter_checker_gates",
    "format_doctor_summary",
    "main",
    "resolve_drafter_and_checker_slots",
    "run_drafter_and_checker",
    "run_drafter_checker_gate_loop",
    "run_model_check",
]
