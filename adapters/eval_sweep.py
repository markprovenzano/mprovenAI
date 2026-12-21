"""Async multi-slot eval sweep, actionable scoreboard, and routing-feedback CLI.

Lives strictly outside ``src/mprovenAI/`` under ``adapters/`` so core harness and
pure projection modules keep zero imports from external evaluation adapters.
Discovers ready local and cloud model slots dynamically via ``run_runtime_doctor``,
runs cloud slots concurrently while serializing local GPU slots behind a dedicated
lock, enforces fail-closed ``AuditVerdict`` evaluation, logs redacted trajectories,
and builds empirical routing-feedback snapshots and concise plain-English scoreboards.

Focused helpers live under ``adapters/eval_parts`` and stay re-exported here.
"""

from adapters.eval_parts import (
    DEFAULT_EVAL_HARNESS_ID,
    DEFAULT_GOLDEN_TRAJECTORIES_PATH,
    DEFAULT_GOLDEN_TRAJECTORY_SCHEMA,
    DEFAULT_MAX_CASES,
    DEFAULT_MAX_CONCURRENCY,
    DEFAULT_ROLES_CATALOG_PATH,
    DEFAULT_SKILLS_CATALOG_PATH,
    RATE_LIMIT_STATUS_CODE,
    VALID_SWEEP_SCOPES,
    DoctorRunner,
    GateLoopRunner,
    build_eval_cases,
    build_eval_sweep_arg_parser,
    build_routing_feedback_snapshot,
    derive_actionable_recommendations,
    digest_trajectory_jsonl,
    discover_sweep_slots,
    evaluate_golden_trajectory,
    evaluate_golden_trajectory_suite,
    format_actionable_scoreboard,
    format_golden_trajectory_report,
    format_variant_label,
    load_golden_trajectories,
    load_recorded_traces,
    main,
    normalize_run_trace,
    parse_capacity_split,
    parse_variant_specs,
    plan_exploration_rotation,
    run_eval_sweep,
    schedule_sweep_jobs,
    summarize_sweep_results,
    write_routing_feedback_json,
)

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

if __name__ == "__main__":
    raise SystemExit(main())
