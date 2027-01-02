"""Focused stdlib helpers for async multi-slot eval sweeps, lazily re-exported via PEP 562."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .benchmarks.gate_ratchet_rollout import (  # noqa: F401
        DEFAULT_GATE_RATCHET_LOG_PATH,
        GATE_RATCHET_LOG_ENV,
        evaluate_shadow_gate_rollout,
        format_gate_ratchet_rollout_report,
        load_gate_ratchet_canaries,
    )
    from .benchmarks.golden_trajectories import (  # noqa: F401
        DEFAULT_GOLDEN_TRAJECTORIES_PATH,
        DEFAULT_GOLDEN_TRAJECTORY_SCHEMA,
        evaluate_golden_trajectory,
        evaluate_golden_trajectory_suite,
        format_golden_trajectory_report,
        load_golden_trajectories,
        load_recorded_traces,
        normalize_run_trace,
    )
    from .benchmarks.trace_regression import (  # noqa: F401
        convert_failing_trace_to_regression_case,
        extract_regression_cases_from_jsonl,
        format_trace_regression_summary,
        is_failing_trajectory,
    )
    from .canaries.canary_eval import (  # noqa: F401
        build_reviewer_canary_cases,
        grade_reviewer_canary_response,
        summarize_skill_lift_telemetry,
    )
    from .canaries.skill_lift import (  # noqa: F401
        compute_panel_provider_diversity,
        format_skill_lift_table_lines,
        select_cross_provider_panel,
    )
    from .cli import build_eval_sweep_arg_parser, main  # noqa: F401
    from .execution.runner import (  # noqa: F401
        DEFAULT_EVAL_HARNESS_ID,
        DEFAULT_MAX_CONCURRENCY,
        RATE_LIMIT_STATUS_CODE,
        VALID_SWEEP_SCOPES,
        DoctorRunner,
        GateLoopRunner,
        discover_sweep_slots,
        run_eval_sweep,
    )
    from .scheduling.cases import (  # noqa: F401
        DEFAULT_MAX_CASES,
        DEFAULT_ROLES_CATALOG_PATH,
        DEFAULT_SKILLS_CATALOG_PATH,
        build_eval_cases,
        schedule_sweep_jobs,
    )
    from .scheduling.exploration import (  # noqa: F401
        parse_capacity_split,
        plan_exploration_rotation,
    )
    from .scheduling.explore_state import (  # noqa: F401
        DEGRADED_COOLDOWN_SECONDS,
        active_degraded_cooldown_keys,
        load_explore_state,
        record_degraded_cooldown,
        save_explore_state,
    )
    from .scheduling.variants import format_variant_label, parse_variant_specs  # noqa: F401
    from .scoring.digest import (  # noqa: F401
        build_routing_feedback_snapshot,
        derive_actionable_recommendations,
        digest_trajectory_jsonl,
        format_actionable_scoreboard,
        summarize_sweep_results,
        write_routing_feedback_json,
    )
    from .scoring.version_provenance import (  # noqa: F401
        attach_run_version_provenance,
        build_baseline_version_fingerprint,
        build_version_provenance,
        compute_dataset_revision,
        compute_prompt_template_hash,
        detect_version_drift,
    )

_LAZY_MODULE_EXPORTS: dict[str, str] = {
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
    "adapters.eval_parts.benchmarks.trace_regression": (
        "convert_failing_trace_to_regression_case extract_regression_cases_from_jsonl "
        "format_trace_regression_summary is_failing_trajectory"
    ),
    "adapters.eval_parts.canaries.canary_eval": (
        "build_reviewer_canary_cases grade_reviewer_canary_response summarize_skill_lift_telemetry"
    ),
    "adapters.eval_parts.canaries.skill_lift": (
        "compute_panel_provider_diversity format_skill_lift_table_lines select_cross_provider_panel"
    ),
    "adapters.eval_parts.cli": "build_eval_sweep_arg_parser main",
    "adapters.eval_parts.execution.runner": (
        "DEFAULT_EVAL_HARNESS_ID DEFAULT_MAX_CONCURRENCY RATE_LIMIT_STATUS_CODE "
        "VALID_SWEEP_SCOPES DoctorRunner GateLoopRunner discover_sweep_slots run_eval_sweep"
    ),
    "adapters.eval_parts.scheduling.cases": (
        "DEFAULT_MAX_CASES DEFAULT_ROLES_CATALOG_PATH DEFAULT_SKILLS_CATALOG_PATH "
        "build_eval_cases schedule_sweep_jobs"
    ),
    "adapters.eval_parts.scheduling.exploration": "parse_capacity_split plan_exploration_rotation",
    "adapters.eval_parts.scheduling.explore_state": (
        "DEGRADED_COOLDOWN_SECONDS active_degraded_cooldown_keys load_explore_state "
        "record_degraded_cooldown save_explore_state"
    ),
    "adapters.eval_parts.scheduling.variants": "format_variant_label parse_variant_specs",
    "adapters.eval_parts.scoring.digest": (
        "build_routing_feedback_snapshot derive_actionable_recommendations "
        "digest_trajectory_jsonl format_actionable_scoreboard summarize_sweep_results "
        "write_routing_feedback_json"
    ),
    "adapters.eval_parts.scoring.version_provenance": (
        "attach_run_version_provenance build_baseline_version_fingerprint "
        "build_version_provenance compute_dataset_revision compute_prompt_template_hash "
        "detect_version_drift"
    ),
}

_EXPORT_TO_MODULE: dict[str, str] = {
    symbol: module_name
    for module_name, symbols in _LAZY_MODULE_EXPORTS.items()
    for symbol in symbols.split()
}

__all__: list[str] = sorted(_EXPORT_TO_MODULE)  # noqa: PLE0605


def __getattr__(name: str) -> Any:
    """Resolve and cache eval-sweep helper symbols lazily without eager cycle fan-out."""
    module_name = _EXPORT_TO_MODULE.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Return sorted module attributes including all lazy re-exports."""
    return sorted({*globals(), *__all__})
