"""Focused model-check helpers lazily re-exported by ``adapters.model_check``."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .checker import run_drafter_and_checker  # noqa: F401
    from .cli import main  # noqa: F401
    from .constants import (  # noqa: F401
        DEFAULT_HARNESSES_CATALOG_PATH,
        DEFAULT_MODELS_CATALOG_PATH,
        DEFAULT_ROLE_SYSTEM_INSTRUCTIONS,
        DEFAULT_ROUTERS_CATALOG_PATH,
        DEFAULT_SECRETS_CATALOG_PATH,
        MAX_MODEL_CHECK_OUTPUT_CHARS,
    )
    from .evaluation import (  # noqa: F401
        build_metrics_rollup,
        classify_checker_agreement,
        evaluate_drafter_checker_gates,
    )
    from .feedback_routing import (  # noqa: F401
        DEFAULT_ROUTING_FEEDBACK_PATH,
        load_routing_feedback,
        rank_candidates_with_feedback,
    )
    from .gate_loop import run_drafter_checker_gate_loop  # noqa: F401
    from .reports import format_doctor_summary, format_model_check_summary  # noqa: F401
    from .runner import run_model_check  # noqa: F401
    from .slot_resolution import resolve_drafter_and_checker_slots  # noqa: F401
    from .telemetry_log import append_trajectory_jsonl  # noqa: F401
    from .verdict import (  # noqa: F401
        AUDIT_VERDICT_CHECKER_PROMPT,
        AUDIT_VERDICT_SCHEMA_PATH,
        AUDIT_VERDICT_SYSTEM_INSTRUCTION,
        classify_audit_verdict,
        load_audit_verdict_schema,
        looks_like_audit_verdict,
        validate_audit_verdict,
    )

_LAZY_MODULE_EXPORTS: dict[str, str] = {
    "adapters.model_check_parts.checker": "run_drafter_and_checker",
    "adapters.model_check_parts.cli": "main",
    "adapters.model_check_parts.constants": (
        "DEFAULT_HARNESSES_CATALOG_PATH DEFAULT_MODELS_CATALOG_PATH "
        "DEFAULT_ROLE_SYSTEM_INSTRUCTIONS DEFAULT_ROUTERS_CATALOG_PATH "
        "DEFAULT_SECRETS_CATALOG_PATH MAX_MODEL_CHECK_OUTPUT_CHARS"
    ),
    "adapters.model_check_parts.evaluation": (
        "build_metrics_rollup classify_checker_agreement evaluate_drafter_checker_gates"
    ),
    "adapters.model_check_parts.feedback_routing": (
        "DEFAULT_ROUTING_FEEDBACK_PATH load_routing_feedback rank_candidates_with_feedback"
    ),
    "adapters.model_check_parts.gate_loop": "run_drafter_checker_gate_loop",
    "adapters.model_check_parts.reports": "format_doctor_summary format_model_check_summary",
    "adapters.model_check_parts.runner": "run_model_check",
    "adapters.model_check_parts.slot_resolution": "resolve_drafter_and_checker_slots",
    "adapters.model_check_parts.telemetry_log": "append_trajectory_jsonl",
    "adapters.model_check_parts.verdict": (
        "AUDIT_VERDICT_CHECKER_PROMPT AUDIT_VERDICT_SCHEMA_PATH "
        "AUDIT_VERDICT_SYSTEM_INSTRUCTION classify_audit_verdict "
        "load_audit_verdict_schema looks_like_audit_verdict validate_audit_verdict"
    ),
}

_EXPORT_TO_MODULE: dict[str, str] = {
    symbol: module_name
    for module_name, symbols in _LAZY_MODULE_EXPORTS.items()
    for symbol in symbols.split()
}

__all__: list[str] = sorted(_EXPORT_TO_MODULE)  # noqa: PLE0605


def __getattr__(name: str) -> Any:
    """Resolve and cache model-check helper symbols lazily without cycle fan-out."""
    module_name = _EXPORT_TO_MODULE.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Return sorted module attributes including all lazy re-exports."""
    return sorted({*globals(), *__all__})
