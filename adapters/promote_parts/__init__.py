"""Promote-via-PR boundary helpers for eval sweeps and automated dogfood loops."""

from .pr_boundary import (
    PROTECTED_BRANCHES,
    PromotionRequest,
    promote_dogfood_result_via_pr,
    promote_via_pr_boundary,
    validate_feature_branch_name,
)
from .scorecard_diff import generate_scorecard_diff, render_scorecard_pr_body

__all__ = [
    "PROTECTED_BRANCHES",
    "PromotionRequest",
    "generate_scorecard_diff",
    "promote_dogfood_result_via_pr",
    "promote_via_pr_boundary",
    "render_scorecard_pr_body",
    "validate_feature_branch_name",
]
