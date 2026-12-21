"""Focused stdlib helpers for async multi-slot eval sweeps and routing-feedback digests."""

from .cases import (
    DEFAULT_MAX_CASES,
    DEFAULT_ROLES_CATALOG_PATH,
    DEFAULT_SKILLS_CATALOG_PATH,
    build_eval_cases,
    schedule_sweep_jobs,
)
from .cli import build_eval_sweep_arg_parser, main
from .digest import (
    build_routing_feedback_snapshot,
    derive_actionable_recommendations,
    digest_trajectory_jsonl,
    format_actionable_scoreboard,
    summarize_sweep_results,
    write_routing_feedback_json,
)
from .exploration import parse_capacity_split, plan_exploration_rotation
from .golden_trajectories import (
    DEFAULT_GOLDEN_TRAJECTORIES_PATH,
    DEFAULT_GOLDEN_TRAJECTORY_SCHEMA,
    evaluate_golden_trajectory,
    evaluate_golden_trajectory_suite,
    format_golden_trajectory_report,
    load_golden_trajectories,
    load_recorded_traces,
    normalize_run_trace,
)
from .runner import (
    DEFAULT_EVAL_HARNESS_ID,
    DEFAULT_MAX_CONCURRENCY,
    RATE_LIMIT_STATUS_CODE,
    VALID_SWEEP_SCOPES,
    DoctorRunner,
    GateLoopRunner,
    discover_sweep_slots,
    run_eval_sweep,
)
from .variants import format_variant_label, parse_variant_specs

__all__ = [
    "DEFAULT_EVAL_HARNESS_ID",
    "DEFAULT_GOLDEN_TRAJECTORIES_PATH",
    "DEFAULT_GOLDEN_TRAJECTORY_SCHEMA",
    "DEFAULT_MAX_CASES",
    "DEFAULT_MAX_CONCURRENCY",
    "DEFAULT_ROLES_CATALOG_PATH",
    "DEFAULT_SKILLS_CATALOG_PATH",
    "RATE_LIMIT_STATUS_CODE",
    "VALID_SWEEP_SCOPES",
    "DoctorRunner",
    "GateLoopRunner",
    "build_eval_cases",
    "build_eval_sweep_arg_parser",
    "build_routing_feedback_snapshot",
    "derive_actionable_recommendations",
    "digest_trajectory_jsonl",
    "discover_sweep_slots",
    "evaluate_golden_trajectory",
    "evaluate_golden_trajectory_suite",
    "format_actionable_scoreboard",
    "format_golden_trajectory_report",
    "format_variant_label",
    "load_golden_trajectories",
    "load_recorded_traces",
    "main",
    "normalize_run_trace",
    "parse_capacity_split",
    "parse_variant_specs",
    "plan_exploration_rotation",
    "run_eval_sweep",
    "schedule_sweep_jobs",
    "summarize_sweep_results",
    "write_routing_feedback_json",
]
