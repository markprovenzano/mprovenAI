"""Promote-via-PR boundary helpers for eval sweeps and automated dogfood loops."""

from .one_change import (
    DEFAULT_ONE_CHANGE_AUDIT_PATH,
    ONE_CHANGE_AUDIT_ENV,
    OneChangeExperimentConfig,
    append_one_change_audit_record,
    resolve_one_change_audit_path,
    run_one_change_experiment,
    validate_single_change_scope,
)
from .pr_boundary import (
    PROTECTED_BRANCHES,
    PromotionRequest,
    promote_dogfood_result_via_pr,
    promote_via_pr_boundary,
    validate_feature_branch_name,
)
from .scorecard_diff import generate_scorecard_diff, render_scorecard_pr_body

__all__ = [
    "DEFAULT_ONE_CHANGE_AUDIT_PATH",
    "ONE_CHANGE_AUDIT_ENV",
    "PROTECTED_BRANCHES",
    "OneChangeExperimentConfig",
    "PromotionRequest",
    "append_one_change_audit_record",
    "generate_scorecard_diff",
    "promote_dogfood_result_via_pr",
    "promote_via_pr_boundary",
    "render_scorecard_pr_body",
    "resolve_one_change_audit_path",
    "run_one_change_experiment",
    "validate_feature_branch_name",
    "validate_single_change_scope",
]
