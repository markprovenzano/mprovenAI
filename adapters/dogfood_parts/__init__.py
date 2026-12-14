"""Focused stdlib helpers for the headless autonomous dogfood builder engine."""

from adapters.dogfood_parts.cli import (
    DEFAULT_SUMMARY_DIFF_CHARS,
    build_dogfood_arg_parser,
    format_dogfood_summary,
    main,
)
from adapters.dogfood_parts.context import (
    DEFAULT_MAX_CONTEXT_CHARS,
    collect_target_file_context,
    draft_with_catalog_failover,
)
from adapters.dogfood_parts.external_workspace import (
    MPROVENAI_REPO_ROOT,
    resolve_catalog_root,
)
from adapters.dogfood_parts.loop import (
    DEFAULT_HARNESS_ID,
    DEFAULT_RESILIENCE_CATALOG_PATH,
    CheckerLoopRunner,
    DrafterCallback,
    VerificationRunner,
    resolve_dogfood_retry_cap,
    run_dogfood_builder_loop,
)
from adapters.dogfood_parts.patcher import (
    CATALOG_PATH_SEGMENT,
    DEFAULT_MAX_DIFF_CHARS,
    PROTECTED_PATH_SEGMENTS,
    VALID_PATCH_ACTIONS,
    FileSnapshot,
    PatchApplyResult,
    PatchOperation,
    WorkspaceSnapshot,
    apply_patch_set,
    normalize_patch_operations,
    render_replace_content,
    resolve_batch_contents,
    rollback_workspace_snapshot,
    validate_patch_path,
)
from adapters.dogfood_parts.verifier import (
    DEFAULT_MAX_FAILURE_LINES,
    DEFAULT_MAX_SUMMARY_CHARS,
    build_dogfood_sandbox_policy,
    extract_failure_summary,
    run_dogfood_verification,
)

__all__ = [
    "CATALOG_PATH_SEGMENT",
    "DEFAULT_HARNESS_ID",
    "DEFAULT_MAX_CONTEXT_CHARS",
    "DEFAULT_MAX_DIFF_CHARS",
    "DEFAULT_MAX_FAILURE_LINES",
    "DEFAULT_MAX_SUMMARY_CHARS",
    "DEFAULT_RESILIENCE_CATALOG_PATH",
    "DEFAULT_SUMMARY_DIFF_CHARS",
    "MPROVENAI_REPO_ROOT",
    "PROTECTED_PATH_SEGMENTS",
    "VALID_PATCH_ACTIONS",
    "CheckerLoopRunner",
    "DrafterCallback",
    "FileSnapshot",
    "PatchApplyResult",
    "PatchOperation",
    "VerificationRunner",
    "WorkspaceSnapshot",
    "apply_patch_set",
    "build_dogfood_arg_parser",
    "build_dogfood_sandbox_policy",
    "collect_target_file_context",
    "draft_with_catalog_failover",
    "extract_failure_summary",
    "format_dogfood_summary",
    "main",
    "normalize_patch_operations",
    "render_replace_content",
    "resolve_batch_contents",
    "resolve_catalog_root",
    "resolve_dogfood_retry_cap",
    "rollback_workspace_snapshot",
    "run_dogfood_builder_loop",
    "run_dogfood_verification",
    "validate_patch_path",
]
