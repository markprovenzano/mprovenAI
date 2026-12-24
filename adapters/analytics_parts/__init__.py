"""Derived eval analytics warehouse projection helpers."""

from .cli import (
    add_analytics_projection_args,
    add_reward_calibration_args,
    format_analytics_projection_summary,
    format_reward_calibration_summary,
    handle_analytics_projection_cli,
    handle_reward_calibration_cli,
)
from .income_reach import (
    compute_actual_outcome_value,
    compute_potential_income_ev,
    load_income_reach_policy,
    load_reach_outcomes,
    shape_income_reach_reward,
)
from .paths import (
    ANALYTICS_DB_PATH_ENV,
    DEFAULT_ANALYTICS_DIR,
    DEFAULT_EVAL_TRACE_PATH,
    DEFAULT_REACH_OUTCOMES_PATH,
    DEFAULT_REWARD_CALIBRATION_PATH,
    REACH_OUTCOMES_PATH_ENV,
    REWARD_CALIBRATION_PATH_ENV,
    resolve_analytics_db_path,
    resolve_reach_outcomes_path,
    resolve_reward_calibration_path,
    resolve_trajectory_input_path,
)
from .project import project_eval_analytics
from .reward_loop import calibrate_income_reach_rewards, read_warehouse_views

__all__ = [
    "ANALYTICS_DB_PATH_ENV",
    "DEFAULT_ANALYTICS_DIR",
    "DEFAULT_EVAL_TRACE_PATH",
    "DEFAULT_REACH_OUTCOMES_PATH",
    "DEFAULT_REWARD_CALIBRATION_PATH",
    "REACH_OUTCOMES_PATH_ENV",
    "REWARD_CALIBRATION_PATH_ENV",
    "add_analytics_projection_args",
    "add_reward_calibration_args",
    "calibrate_income_reach_rewards",
    "compute_actual_outcome_value",
    "compute_potential_income_ev",
    "format_analytics_projection_summary",
    "format_reward_calibration_summary",
    "handle_analytics_projection_cli",
    "handle_reward_calibration_cli",
    "load_income_reach_policy",
    "load_reach_outcomes",
    "project_eval_analytics",
    "read_warehouse_views",
    "resolve_analytics_db_path",
    "resolve_reach_outcomes_path",
    "resolve_reward_calibration_path",
    "resolve_trajectory_input_path",
    "shape_income_reach_reward",
]
