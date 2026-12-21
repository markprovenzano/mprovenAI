"""Thin facade for the PR-only promotion boundary and eval scorecard diff generator."""

from __future__ import annotations

from adapters.promote_parts.pr_boundary import (
    DEFAULT_REPO,
    PROTECTED_BRANCHES,
    PromotionRequest,
    promote_dogfood_result_via_pr,
    promote_via_pr_boundary,
    validate_feature_branch_name,
)
from adapters.promote_parts.scorecard_diff import (
    generate_scorecard_diff,
    render_scorecard_pr_body,
)

__all__ = [
    "DEFAULT_REPO",
    "PROTECTED_BRANCHES",
    "PromotionRequest",
    "generate_scorecard_diff",
    "promote_dogfood_result_via_pr",
    "promote_via_pr_boundary",
    "render_scorecard_pr_body",
    "validate_feature_branch_name",
]
