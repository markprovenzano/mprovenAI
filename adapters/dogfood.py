"""Headless, catalog-driven autonomous dogfood builder engine under ``adapters/``.

Lives strictly outside ``src/mprovenAI/`` so core harness and pure projection modules
keep zero imports from external execution adapters. Orchestrates workspace-confined
atomic patching with snapshot rollback, sandboxed zero-token gate and unit-test
self-repair retries, and cross-model diff verification while keeping human approval
mandatory ahead of Git commit, push, or pull request actions.

Focused helpers live under ``adapters/dogfood_parts`` and stay re-exported here.
"""

from adapters.dogfood_parts import (
    CATALOG_PATH_SEGMENT,
    DEFAULT_HARNESS_ID,
    DEFAULT_MAX_DIFF_CHARS,
    DEFAULT_MAX_FAILURE_LINES,
    DEFAULT_MAX_SUMMARY_CHARS,
    DEFAULT_RESILIENCE_CATALOG_PATH,
    PROTECTED_PATH_SEGMENTS,
    VALID_PATCH_ACTIONS,
    CheckerLoopRunner,
    DrafterCallback,
    FileSnapshot,
    PatchApplyResult,
    PatchOperation,
    VerificationRunner,
    WorkspaceSnapshot,
    apply_patch_set,
    build_dogfood_sandbox_policy,
    extract_failure_summary,
    normalize_patch_operations,
    resolve_dogfood_retry_cap,
    rollback_workspace_snapshot,
    run_dogfood_builder_loop,
    run_dogfood_verification,
    validate_patch_path,
)

__all__ = [
    "CATALOG_PATH_SEGMENT",
    "DEFAULT_HARNESS_ID",
    "DEFAULT_MAX_DIFF_CHARS",
    "DEFAULT_MAX_FAILURE_LINES",
    "DEFAULT_MAX_SUMMARY_CHARS",
    "DEFAULT_RESILIENCE_CATALOG_PATH",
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
    "build_dogfood_sandbox_policy",
    "extract_failure_summary",
    "normalize_patch_operations",
    "resolve_dogfood_retry_cap",
    "rollback_workspace_snapshot",
    "run_dogfood_builder_loop",
    "run_dogfood_verification",
    "validate_patch_path",
]
