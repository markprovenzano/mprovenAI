"""Golden benchmarks, executable graders, golden trajectories, gate rollouts, and regressions."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .benchmarks import (  # noqa: F401
        attach_benchmark_grade,
        benchmark_sweep_cases,
        grade_benchmark_response,
        load_eval_benchmarks,
        select_cases,
    )
    from .gate_ratchet_rollout import (  # noqa: F401
        DEFAULT_GATE_RATCHET_LOG_PATH,
        GATE_RATCHET_LOG_ENV,
        evaluate_shadow_gate_rollout,
        format_gate_ratchet_rollout_report,
        load_gate_ratchet_canaries,
    )
    from .golden_trajectories import (  # noqa: F401
        DEFAULT_GOLDEN_TRAJECTORIES_PATH,
        DEFAULT_GOLDEN_TRAJECTORY_SCHEMA,
        evaluate_golden_trajectory,
        evaluate_golden_trajectory_suite,
        format_golden_trajectory_report,
        load_golden_trajectories,
        load_recorded_traces,
        normalize_run_trace,
    )
    from .real_work_graders import (  # noqa: F401
        grade_executable_code_patch,
        grade_strict_extraction,
        grade_tool_grounding,
        rank_benchmark_cases_by_coverage,
    )
    from .trace_regression import (  # noqa: F401
        convert_failing_trace_to_regression_case,
        extract_regression_cases_from_jsonl,
        format_trace_regression_summary,
        is_failing_trajectory,
    )

_LAZY_MODULE_EXPORTS: dict[str, str] = {
    "adapters.eval_parts.benchmarks.benchmarks": (
        "attach_benchmark_grade benchmark_sweep_cases grade_benchmark_response "
        "load_eval_benchmarks select_cases"
    ),
    "adapters.eval_parts.benchmarks.gate_ratchet_rollout": (
        "DEFAULT_GATE_RATCHET_LOG_PATH GATE_RATCHET_LOG_ENV evaluate_shadow_gate_rollout "
        "format_gate_ratchet_rollout_report load_gate_ratchet_canaries"
    ),
    "adapters.eval_parts.benchmarks.golden_trajectories": (
        "DEFAULT_GOLDEN_TRAJECTORIES_PATH DEFAULT_GOLDEN_TRAJECTORY_SCHEMA "
        "evaluate_golden_trajectory evaluate_golden_trajectory_suite "
        "format_golden_trajectory_report load_golden_trajectories load_recorded_traces "
        "normalize_run_trace"
    ),
    "adapters.eval_parts.benchmarks.real_work_graders": (
        "grade_executable_code_patch grade_strict_extraction "
        "grade_tool_grounding rank_benchmark_cases_by_coverage"
    ),
    "adapters.eval_parts.benchmarks.trace_regression": (
        "convert_failing_trace_to_regression_case extract_regression_cases_from_jsonl "
        "format_trace_regression_summary is_failing_trajectory"
    ),
}

_EXPORT_TO_MODULE: dict[str, str] = {
    symbol: module_name
    for module_name, symbols in _LAZY_MODULE_EXPORTS.items()
    for symbol in symbols.split()
}

__all__: list[str] = sorted(_EXPORT_TO_MODULE)  # noqa: PLE0605


def __getattr__(name: str) -> Any:
    """Resolve and cache benchmark subpackage exports lazily."""
    module_name = _EXPORT_TO_MODULE.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Return sorted module attributes including all lazy re-exports."""
    return sorted({*globals(), *__all__})
