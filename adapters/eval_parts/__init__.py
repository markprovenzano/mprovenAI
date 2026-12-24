"""Focused stdlib helpers for async multi-slot eval sweeps and routing-feedback digests."""

from .canary_eval import (
    build_reviewer_canary_cases,
    grade_reviewer_canary_response,
    summarize_skill_lift_telemetry,
)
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
from .explore_state import (
    DEGRADED_COOLDOWN_SECONDS,
    active_degraded_cooldown_keys,
    load_explore_state,
    record_degraded_cooldown,
    save_explore_state,
)
from .gate_ratchet_rollout import (
    DEFAULT_GATE_RATCHET_LOG_PATH,
    GATE_RATCHET_LOG_ENV,
    evaluate_shadow_gate_rollout,
    format_gate_ratchet_rollout_report,
    load_gate_ratchet_canaries,
)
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
from .skill_lift_report import (
    compute_panel_provider_diversity,
    format_skill_lift_table_lines,
    select_cross_provider_panel,
)
from .trace_regression import (
    convert_failing_trace_to_regression_case,
    extract_regression_cases_from_jsonl,
    format_trace_regression_summary,
    is_failing_trajectory,
)
from .variants import format_variant_label, parse_variant_specs
from .version_provenance import (
    attach_run_version_provenance,
    build_baseline_version_fingerprint,
    build_version_provenance,
    compute_dataset_revision,
    compute_prompt_template_hash,
    detect_version_drift,
)

__all__ = [
    "DEFAULT_EVAL_HARNESS_ID",
    "DEFAULT_GATE_RATCHET_LOG_PATH",
    "DEFAULT_GOLDEN_TRAJECTORIES_PATH",
    "DEFAULT_GOLDEN_TRAJECTORY_SCHEMA",
    "DEFAULT_MAX_CASES",
    "DEFAULT_MAX_CONCURRENCY",
    "DEFAULT_ROLES_CATALOG_PATH",
    "DEFAULT_SKILLS_CATALOG_PATH",
    "DEGRADED_COOLDOWN_SECONDS",
    "GATE_RATCHET_LOG_ENV",
    "RATE_LIMIT_STATUS_CODE",
    "VALID_SWEEP_SCOPES",
    "DoctorRunner",
    "GateLoopRunner",
    "active_degraded_cooldown_keys",
    "attach_run_version_provenance",
    "build_baseline_version_fingerprint",
    "build_eval_cases",
    "build_eval_sweep_arg_parser",
    "build_reviewer_canary_cases",
    "build_routing_feedback_snapshot",
    "build_version_provenance",
    "compute_dataset_revision",
    "compute_panel_provider_diversity",
    "compute_prompt_template_hash",
    "convert_failing_trace_to_regression_case",
    "derive_actionable_recommendations",
    "detect_version_drift",
    "digest_trajectory_jsonl",
    "discover_sweep_slots",
    "evaluate_golden_trajectory",
    "evaluate_golden_trajectory_suite",
    "evaluate_shadow_gate_rollout",
    "extract_regression_cases_from_jsonl",
    "format_actionable_scoreboard",
    "format_gate_ratchet_rollout_report",
    "format_golden_trajectory_report",
    "format_skill_lift_table_lines",
    "format_trace_regression_summary",
    "format_variant_label",
    "grade_reviewer_canary_response",
    "is_failing_trajectory",
    "load_explore_state",
    "load_gate_ratchet_canaries",
    "load_golden_trajectories",
    "load_recorded_traces",
    "main",
    "normalize_run_trace",
    "parse_capacity_split",
    "parse_variant_specs",
    "plan_exploration_rotation",
    "record_degraded_cooldown",
    "run_eval_sweep",
    "save_explore_state",
    "schedule_sweep_jobs",
    "select_cross_provider_panel",
    "summarize_skill_lift_telemetry",
    "summarize_sweep_results",
    "write_routing_feedback_json",
]
