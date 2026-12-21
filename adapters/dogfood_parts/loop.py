"""Headless catalog-driven autonomous dogfood builder loop orchestration.

Coordinates bounded target-file context, catalog drafter failover, confined atomic
patching with snapshot rollback, sandboxed gate/test self-repair retries, and
cross-model diff verification awaiting explicit human approval before Git actions.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.budget import CycleBudgetConfig, CycleBudgetTracker
from adapters.dogfood_parts.approval import finalize_dogfood_review
from adapters.dogfood_parts.budget_state import (
    attach_dogfood_budget,
    draft_attempt_with_budget,
    init_dogfood_budget_tracker,
    settle_non_verified_outcome,
)
from adapters.dogfood_parts.claim_verification import (
    attach_claim_verification,
    settle_claim_gate,
)
from adapters.dogfood_parts.context import (
    DEFAULT_MAX_CONTEXT_CHARS,
    collect_target_file_context,
    draft_with_catalog_failover,
)
from adapters.dogfood_parts.external_workspace import (
    build_dogfood_result as _build_result,
)
from adapters.dogfood_parts.external_workspace import (
    prepare_dogfood_catalog_context,
    record_dogfood_trajectory,
)
from adapters.dogfood_parts.one_change_guard import (
    build_attempt_record as _attempt_record,
)
from adapters.dogfood_parts.one_change_guard import (
    check_dogfood_single_diff,
    record_dogfood_one_change_audit,
)
from adapters.dogfood_parts.patcher import (
    PatchApplyResult,
    apply_patch_set,
    rollback_workspace_snapshot,
)
from adapters.dogfood_parts.task_paths import merge_task_target_files
from adapters.dogfood_parts.tool_receipts import execute_declared_tools
from adapters.dogfood_parts.verifier import (
    DEFAULT_HARNESS_ID,
    DEFAULT_RESILIENCE_CATALOG_PATH,
    resolve_dogfood_retry_cap,
    run_dogfood_verification,
)
from adapters.sandbox import SandboxPolicy, SandboxProcessRunner

DrafterCallback = Callable[[Mapping[str, Any]], Mapping[str, Any]]
VerificationRunner = Callable[..., Mapping[str, Any]]
CheckerLoopRunner = Callable[..., Mapping[str, Any]]


def _apply_scoped_patch(root: Path, draft: Mapping[str, Any], cfg: Mapping[str, Any]) -> Any:
    """Enforce optional single-diff scope before delegating to ``apply_patch_set``."""
    if scope_err := check_dogfood_single_diff(
        draft.get("patches", ()),
        single_diff_only=bool(cfg.get("single_diff_only", False)),
        max_changed_files=cfg.get("max_changed_files"),
    ):
        return PatchApplyResult(False, (), None, (scope_err,), "", retryable=True)
    return apply_patch_set(
        root, draft.get("patches", ()), protect_catalogs=bool(cfg["protect_catalogs"])
    )


def _run_attempt_loop(
    cfg: Mapping[str, Any], verify_fn: Callable[[Sequence[str]], Mapping[str, Any]]
) -> dict[str, Any]:
    """Execute bounded draft, confined patch, verify, and rollback-on-failure attempts."""
    root, max_attempts = cfg["root"], int(cfg["max_attempts"])
    drafter_cb, tracker = cfg["drafter_callback"], cfg.get("budget_tracker")
    draft_cfg = {**cfg.get("anchored_catalogs", {}), **cfg["model_cfg"]}
    attempts: list[dict[str, Any]] = []
    prev_failure, last_verif, last_claim = "", None, None
    for idx in range(1, max_attempts + 1):
        ctx = {
            "task": cfg["task_prompt"],
            "attempt": idx,
            "max_attempts": max_attempts,
            "workspace_root": str(root),
            "target_files": list(cfg["target_files"]),
            "target_file_context": cfg["target_file_context"],
            "previous_failure_summary": prev_failure,
        }
        draft, halted = draft_attempt_with_budget(
            idx,
            ctx,
            drafter_cb=drafter_cb,
            draft_fn=draft_with_catalog_failover,
            draft_cfg=draft_cfg,
            tracker=tracker,
        )
        if halted or draft is None:
            return {
                "outcome": "halted",
                "attempts": attempts,
                "last_verification": last_verif,
                "claim_verification": last_claim,
            }
        plan = str(draft.get("plan", "")).strip()
        if draft.get("error"):
            prev_failure = str(draft["error"]).strip()
            attempts.append(_attempt_record(idx, plan, "draft_error", draft, failure=prev_failure))
            continue
        tool_receipts = execute_declared_tools(root, draft)
        patch = _apply_scoped_patch(root, draft, cfg)
        if not patch.applied:
            detail = "; ".join(patch.violations)
            attempts.append(
                _attempt_record(
                    idx, plan, "patch_blocked", draft, violations=patch.violations, failure=detail
                )
            )
            if patch.retryable and idx < max_attempts:
                prev_failure = detail
                continue
            return {
                "outcome": "blocked",
                "attempts": attempts,
                "violations": list(patch.violations),
                "last_verification": last_verif,
                "claim_verification": last_claim,
            }
        last_verif = dict(verify_fn(patch.changed_files))
        last_verif["tool_receipts"] = tool_receipts
        gate = settle_claim_gate(root, draft, patch.changed_files, last_verif, patch.snapshot)
        last_claim = gate["report"]
        if gate["action"] == "accept":
            attempts.append(
                _attempt_record(
                    idx, plan, "passed", draft, applied=True, changed=patch.changed_files
                )
            )
            return {
                "outcome": "verified",
                "attempts": attempts,
                "snapshot": patch.snapshot,
                "changed_files": list(patch.changed_files),
                "diff_summary": patch.diff_summary,
                "last_verification": last_verif,
                "claim_verification": last_claim,
            }
        if gate["action"] == "reject":
            prev_failure = str(gate["failure"])
            attempts.append(
                _attempt_record(
                    idx,
                    plan,
                    "unverified_claims",
                    draft,
                    applied=True,
                    changed=patch.changed_files,
                    failure=prev_failure,
                    rolled_back=True,
                )
            )
            if idx == max_attempts:
                return {
                    "outcome": "unverified_claims",
                    "attempts": attempts,
                    "last_verification": last_verif,
                    "claim_verification": last_claim,
                }
            continue
        rollback_workspace_snapshot(patch.snapshot)
        prev_failure = str(gate["failure"])
        attempts.append(
            _attempt_record(
                idx,
                plan,
                str(last_verif.get("status", "failed")),
                draft,
                applied=True,
                changed=patch.changed_files,
                failure=prev_failure,
                rolled_back=True,
            )
        )
    return {
        "outcome": "exhausted",
        "attempts": attempts,
        "last_verification": last_verif,
        "claim_verification": last_claim,
    }


def run_dogfood_builder_loop(  # noqa: PLR0913
    task_prompt: str,
    workspace_root: Path | str,
    *,
    drafter_callback: DrafterCallback | None = None,
    target_files: Sequence[str] = (),
    test_targets: Sequence[str] = (),
    scoped_gates: bool = False,
    auto_probe: bool = False,
    dry_run: bool = False,
    external_workspace: bool = False,
    catalog_root: Path | str | None = None,
    trajectory_log_path: Path | str | None = None,
    max_retries: int | None = None,
    max_context_chars: int = DEFAULT_MAX_CONTEXT_CHARS,
    harness_id: str = DEFAULT_HARNESS_ID,
    resilience_policy_id: str | None = None,
    resilience_policy: Mapping[str, Any] | None = None,
    sandbox_policy: SandboxPolicy | None = None,
    process_runner: SandboxProcessRunner | None = None,
    verification_runner: VerificationRunner | None = None,
    checker_loop_runner: CheckerLoopRunner | None = None,
    protect_catalogs: bool = True,
    verification_options: Mapping[str, Any] | None = None,
    checker_options: Mapping[str, Any] | None = None,
    budget_config: CycleBudgetConfig | Mapping[str, Any] | None = None,
    budget_tracker: CycleBudgetTracker | None = None,
    stakes: str | None = None,
    single_diff_only: bool = False,
    max_changed_files: int | None = None,
    audit_log_path: Path | str | None = None,
    **checker_kwargs: Any,
) -> dict[str, Any]:
    """Run one headless, bounded, workspace-confined dogfood loop awaiting approval."""
    root, ext_ws = Path(workspace_root), bool(external_workspace)
    model_cfg: dict[str, Any] = {
        **(dict(checker_options) if isinstance(checker_options, Mapping) else {}),
        **checker_kwargs,
    }
    model_cfg["auto_probe"] = bool(auto_probe or model_cfg.get("auto_probe", False))
    cat_root, cat_paths, anchored = prepare_dogfood_catalog_context(
        root, external_workspace=ext_ws, catalog_root=catalog_root, existing_model_cfg=model_cfg
    )
    max_attempts = 1 + resolve_dogfood_retry_cap(
        max_retries=max_retries,
        harness_id=harness_id,
        resilience_policy_id=resilience_policy_id,
        resilience_policy=resilience_policy,
        resilience_catalog_path=cat_paths["resilience"],
        harnesses_catalog_path=cat_paths["harnesses"],
    )
    active_tracker = init_dogfood_budget_tracker(
        budget_tracker=budget_tracker,
        budget_config=budget_config,
        harness_id=harness_id,
        resilience_policy_id=resilience_policy_id,
        resilience_catalog_path=cat_paths["resilience"],
        harnesses_catalog_path=cat_paths["harnesses"],
    )
    resolved_targets = merge_task_target_files(root, task_prompt, target_files)
    ctx_report = (
        collect_target_file_context(root, resolved_targets, max_chars=max_context_chars)
        if resolved_targets
        else {"violations": [], "context_text": ""}
    )
    shared = {"dry_run": dry_run, "external_workspace": ext_ws}
    claim_report: Mapping[str, Any] | None = None
    if ctx_report["violations"]:
        detail = "; ".join(ctx_report["violations"])
        msg = f"Target file context blocked by workspace boundary policy: {detail}"
        result = _build_result("blocked", msg, [], max_attempts, **shared)
    else:
        v_opts: dict[str, Any] = {
            "external_workspace": ext_ws,
            "tools_catalog_path": cat_paths["tools"],
            **(dict(verification_options) if isinstance(verification_options, Mapping) else {}),
            "sandbox_policy": sandbox_policy,
            "test_targets": test_targets,
            "scoped_gates": scoped_gates,
            "process_runner": process_runner,
        }
        run_cfg: dict[str, Any] = {
            "task_prompt": task_prompt,
            "root": root,
            "harness_id": harness_id,
            "stakes": stakes,
            "max_attempts": max_attempts,
            "protect_catalogs": protect_catalogs,
            "single_diff_only": bool(single_diff_only),
            "max_changed_files": max_changed_files,
            "target_files": resolved_targets,
            "target_file_context": str(ctx_report["context_text"]),
            "drafter_callback": drafter_callback,
            "checker_loop_runner": checker_loop_runner,
            "model_cfg": model_cfg,
            "anchored_catalogs": anchored,
            "budget_tracker": active_tracker,
            **shared,
        }
        verifier: VerificationRunner = verification_runner or run_dogfood_verification
        state = _run_attempt_loop(
            run_cfg, lambda changed: verifier(root, changed_files=changed, **v_opts)
        )
        raw_claim = state.get("claim_verification")
        claim_report = raw_claim if isinstance(raw_claim, Mapping) else None
        if state["outcome"] != "verified":
            result = settle_non_verified_outcome(
                state,
                max_attempts=max_attempts,
                tracker=active_tracker,
                shared=shared,
                build_result=_build_result,
            )
        else:
            result = finalize_dogfood_review(state, run_cfg)
    finalized = record_dogfood_trajectory(
        attach_dogfood_budget(attach_claim_verification(result, claim_report), active_tracker),
        trajectory_log_path,
        harness_id=harness_id,
        catalog_root=cat_root,
    )
    return record_dogfood_one_change_audit(
        finalized,
        task_prompt=task_prompt,
        workspace_root=root,
        audit_log_path=audit_log_path,
        single_diff_only=bool(single_diff_only),
    )


__all__ = [
    "DEFAULT_HARNESS_ID",
    "DEFAULT_RESILIENCE_CATALOG_PATH",
    "CheckerLoopRunner",
    "DrafterCallback",
    "VerificationRunner",
    "resolve_dogfood_retry_cap",
    "run_dogfood_builder_loop",
]
