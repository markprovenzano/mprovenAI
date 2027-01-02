"""Paired reviewer canaries, skill-lift telemetry, verifier bias, and silent-drift guards."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .canary_cases import PAIRED_CANARY_DRAFTS, build_reviewer_canary_cases  # noqa: F401
    from .canary_eval import (  # noqa: F401
        attach_reviewer_canary_grade,
        grade_reviewer_canary_response,
        summarize_skill_lift_telemetry,
    )
    from .canary_runner import run_reviewer_canary_job  # noqa: F401
    from .silent_drift import (  # noqa: F401
        format_silent_drift_lines,
        sync_benchmark_baseline_and_silent_drift,
    )
    from .skill_lift import (  # noqa: F401
        compute_panel_provider_diversity,
        format_skill_lift_table_lines,
        select_cross_provider_panel,
    )
    from .verifier_bias import (  # noqa: F401
        calibrate_verifier_bias,
        format_verifier_bias_lines,
        load_verifier_bias_policy,
    )

_LAZY_MODULE_EXPORTS: dict[str, str] = {
    "adapters.eval_parts.canaries.canary_cases": (
        "PAIRED_CANARY_DRAFTS build_reviewer_canary_cases"
    ),
    "adapters.eval_parts.canaries.canary_eval": (
        "attach_reviewer_canary_grade grade_reviewer_canary_response summarize_skill_lift_telemetry"
    ),
    "adapters.eval_parts.canaries.canary_runner": "run_reviewer_canary_job",
    "adapters.eval_parts.canaries.silent_drift": (
        "format_silent_drift_lines sync_benchmark_baseline_and_silent_drift"
    ),
    "adapters.eval_parts.canaries.skill_lift": (
        "compute_panel_provider_diversity format_skill_lift_table_lines select_cross_provider_panel"
    ),
    "adapters.eval_parts.canaries.verifier_bias": (
        "calibrate_verifier_bias format_verifier_bias_lines load_verifier_bias_policy"
    ),
}

_EXPORT_TO_MODULE: dict[str, str] = {
    symbol: module_name
    for module_name, symbols in _LAZY_MODULE_EXPORTS.items()
    for symbol in symbols.split()
}

__all__: list[str] = sorted(_EXPORT_TO_MODULE)  # noqa: PLE0605


def __getattr__(name: str) -> Any:
    """Resolve and cache canary subpackage exports lazily."""
    module_name = _EXPORT_TO_MODULE.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Return sorted module attributes including all lazy re-exports."""
    return sorted({*globals(), *__all__})
