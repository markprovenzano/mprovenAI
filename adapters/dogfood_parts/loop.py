"""Headless catalog-driven autonomous dogfood builder loop orchestration.

Coordinates bounded target-file context, catalog drafter failover, confined atomic
patching with snapshot rollback, sandboxed gate/test self-repair retries, and
cross-model diff verification awaiting explicit human approval before Git actions.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.dogfood_parts.context import (
    DEFAULT_MAX_CONTEXT_CHARS,
    collect_target_file_context,
    draft_with_catalog_failover,
)
from adapters.dogfood_parts.patcher import apply_patch_set, rollback_workspace_snapshot
from adapters.dogfood_parts.verifier import (
    DEFAULT_HARNESS_ID,
    DEFAULT_RESILIENCE_CATALOG_PATH,
    resolve_dogfood_retry_cap,
    run_dogfood_verification,
)
from adapters.model_check import run_drafter_checker_gate_loop
from adapters.sandbox import SandboxPolicy, SandboxProcessRunner
from mprovenAI.harness.runtime_policy import redact_payload_values

DrafterCallback = Callable[[Mapping[str, Any]], Mapping[str, Any]]
VerificationRunner = Callable[..., Mapping[str, Any]]
CheckerLoopRunner = Callable[..., Mapping[str, Any]]


def _build_result(
    status: str, summary: str, attempts: list[dict[str, Any]], max_attempts: int, **extra: Any
) -> dict[str, Any]:
    """Assemble and redact the canonical UI-ready dogfood builder result payload."""
    verif, verdict = extra.get("verification"), extra.get("checker_verdict")
    payload: dict[str, Any] = {
        "status": status,
        "summary": summary,
        "attempts": attempts,
        "changed_files": list(extra.get("changed_files", ())),
        "verification": dict(verif) if isinstance(verif, Mapping) else None,
        "checker_verdict": dict(verdict) if isinstance(verdict, Mapping) else None,
        "approval_required": True,
        "catalogs_mutated": False,
        "dry_run": bool(extra.get("dry_run", False)),
        "rolled_back": bool(extra.get("rolled_back", False)),
        "max_attempts": max_attempts,
        "diff_preview": str(extra.get("diff_preview", "")),
    }
    return dict(redact_payload_values(payload, redact_pii=True))


def _supports_keyword(func: Callable[..., Any], name: str) -> bool:
    """Return True when ``func`` accepts keyword argument ``name`` or ``**kwargs``."""
    try:
        params = inspect.signature(func).parameters.values()
    except (TypeError, ValueError):
        return True
    kw_kinds = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    return any(
        p.kind == inspect.Parameter.VAR_KEYWORD or (p.name == name and p.kind in kw_kinds)
        for p in params
    )


def _resolve_checker_outcome(
    agreement: str, changed: list[str], diff_text: str, snapshot: Any, *, dry_run: bool
) -> tuple[str, str, bool, list[str], str]:
    """Map checker agreement and dry-run flag into status, message, rollback, files, and diff."""
    if agreement == "agreed":
        if dry_run:
            rollback_workspace_snapshot(snapshot)
        tail = " and rolled back" if dry_run else ""
        lead = "Dry-run patch" if dry_run else "Patch"
        msg = f"{lead} verified ({len(changed)} file(s)){tail}; awaiting explicit human approval."
        return "ready_for_approval", msg, dry_run, changed, diff_text
    rollback_workspace_snapshot(snapshot)
    if agreement == "disagreement_flagged":
        msg = (
            "Deterministic checks passed; diff review requested changes and rolled back "
            "the workspace for human review."
        )
        return "disagreement_flagged", msg, True, [], diff_text
    msg = "Cross-model diff review blocked the candidate patch; workspace rolled back."
    return "blocked", msg, True, [], ""


def _finalize_with_checker(state: Mapping[str, Any], cfg: Mapping[str, Any]) -> dict[str, Any]:
    """Delegate cross-model diff verification to ``run_drafter_checker_gate_loop``."""
    runner: CheckerLoopRunner = cfg["checker_loop_runner"] or run_drafter_checker_gate_loop
    changed, diff_text = list(state["changed_files"]), str(state["diff_summary"])
    verif, dry_run, max_attempts = (
        state["last_verification"],
        bool(cfg["dry_run"]),
        cfg["max_attempts"],
    )
    diff_input = (
        f"Goal:\n{str(cfg['task_prompt']).strip()}\n\nChanged files:\n{', '.join(changed)}\n\n"
        f"Verification:\n{verif.get('summary', '')}\n\nUnified diff:\n{diff_text}"
    )
    call_kwargs: dict[str, Any] = {
        "harness_id": cfg["harness_id"],
        "step_name": "dogfood_diff_review",
        "checker_prompt": "Inspect diff and verification summary for mismatches or issues.",
        **cfg["model_cfg"],
    }
    if _supports_keyword(runner, "expect_audit_verdict"):
        call_kwargs.setdefault("expect_audit_verdict", True)
    try:
        gate = dict(
            runner(
                "Review the verified workspace diff against the atomic slice goal for alignment.",
                diff_input,
                **call_kwargs,
            )
        )
    except Exception as exc:
        rollback_workspace_snapshot(state.get("snapshot"))
        detail = f"{type(exc).__name__}: {exc}" if str(exc).strip() else type(exc).__name__
        msg = f"Cross-model diff review halted ({detail}); workspace rolled back cleanly."
        err_kw = {"verification": verif, "dry_run": dry_run, "rolled_back": True}
        return _build_result("blocked", msg, state["attempts"], max_attempts, **err_kw)
    g_map, routing, metrics = gate.get("gates"), gate.get("routing"), gate.get("metrics")
    verdict: dict[str, Any] = {
        "status": str(gate.get("status", "blocked")),
        "agreement_status": str(gate.get("agreement_status", "blocked")),
        "agreement_summary": str(gate.get("agreement_summary", "")),
        "gates_passed": isinstance(g_map, Mapping) and bool(g_map.get("passed", False)),
        "routing": dict(routing) if isinstance(routing, Mapping) else {},
        "metrics": dict(metrics) if isinstance(metrics, Mapping) else {},
        "rl_trajectory_record": gate.get("rl_trajectory_record"),
    }
    status, msg, rolled, out_files, out_diff = _resolve_checker_outcome(
        verdict["agreement_status"], changed, diff_text, state.get("snapshot"), dry_run=dry_run
    )
    ok_kw = {
        "changed_files": out_files,
        "verification": verif,
        "checker_verdict": verdict,
        "dry_run": dry_run,
        "rolled_back": rolled,
        "diff_preview": out_diff,
    }
    return _build_result(status, msg, state["attempts"], max_attempts, **ok_kw)


def _attempt_record(
    idx: int, plan: str, status: str, draft: Mapping[str, Any], **kw: Any
) -> dict[str, Any]:
    """Build one redacted-ready attempt summary record including drafter provenance."""
    raw_attempted = draft.get("attempted_models")
    attempted = (
        [str(m) for m in raw_attempted if str(m).strip()]
        if isinstance(raw_attempted, Sequence) and not isinstance(raw_attempted, str | bytes)
        else []
    )
    slot_val = draft.get("drafter_slot_id")
    slot = str(slot_val).strip() if isinstance(slot_val, str) and slot_val.strip() else None
    return {
        "attempt": idx,
        "plan": plan,
        "drafter_slot_id": slot,
        "attempted_models": attempted,
        "patch_applied": bool(kw.get("applied", False)),
        "changed_files": list(kw.get("changed", ())),
        "policy_violations": list(kw.get("violations", ())),
        "verification_status": status,
        "failure_summary": str(kw.get("failure", "")),
        "rolled_back": bool(kw.get("rolled_back", False)),
    }


def _run_attempt_loop(
    cfg: Mapping[str, Any], verify_fn: Callable[[Sequence[str]], Mapping[str, Any]]
) -> dict[str, Any]:
    """Execute bounded draft, confined patch, verify, and rollback-on-failure attempts."""
    root, max_attempts = cfg["root"], int(cfg["max_attempts"])
    drafter_cb, model_cfg = cfg["drafter_callback"], cfg["model_cfg"]
    attempts: list[dict[str, Any]] = []
    prev_failure, last_verif = "", None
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
        draft = drafter_cb(ctx) if drafter_cb else draft_with_catalog_failover(ctx, model_cfg)
        plan = str(draft.get("plan", "")).strip()
        if draft.get("error"):
            prev_failure = str(draft["error"]).strip()
            attempts.append(_attempt_record(idx, plan, "draft_error", draft, failure=prev_failure))
            continue
        patch = apply_patch_set(
            root, draft.get("patches", ()), protect_catalogs=bool(cfg["protect_catalogs"])
        )
        if not patch.applied:
            detail = "; ".join(patch.violations)
            rec = _attempt_record(
                idx, plan, "patch_blocked", draft, violations=patch.violations, failure=detail
            )
            attempts.append(rec)
            if patch.retryable and idx < max_attempts:
                prev_failure = detail
                continue
            return {
                "outcome": "blocked",
                "attempts": attempts,
                "violations": list(patch.violations),
                "last_verification": last_verif,
            }
        last_verif = verify_fn(patch.changed_files)
        if bool(last_verif.get("passed")):
            rec = _attempt_record(
                idx, plan, "passed", draft, applied=True, changed=patch.changed_files
            )
            attempts.append(rec)
            return {
                "outcome": "verified",
                "attempts": attempts,
                "snapshot": patch.snapshot,
                "changed_files": list(patch.changed_files),
                "diff_summary": patch.diff_summary,
                "last_verification": last_verif,
            }
        rollback_workspace_snapshot(patch.snapshot)
        prev_failure = str(last_verif.get("failure_summary", "")).strip()
        fail_kw = {"applied": True, "changed": patch.changed_files, "failure": prev_failure}
        rec = _attempt_record(
            idx, plan, str(last_verif.get("status", "failed")), draft, rolled_back=True, **fail_kw
        )
        attempts.append(rec)
    return {"outcome": "exhausted", "attempts": attempts, "last_verification": last_verif}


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
    **checker_kwargs: Any,
) -> dict[str, Any]:
    """Run one headless, bounded, workspace-confined dogfood loop awaiting approval."""
    root = Path(workspace_root)
    max_attempts = 1 + resolve_dogfood_retry_cap(
        max_retries=max_retries,
        harness_id=harness_id,
        resilience_policy_id=resilience_policy_id,
        resilience_policy=resilience_policy,
    )
    target_ctx = ""
    if target_files:
        ctx_report = collect_target_file_context(root, target_files, max_chars=max_context_chars)
        if ctx_report["violations"]:
            detail = "; ".join(ctx_report["violations"])
            msg = f"Target file context blocked by workspace boundary policy: {detail}"
            return _build_result("blocked", msg, [], max_attempts, dry_run=dry_run)
        target_ctx = str(ctx_report["context_text"])
    model_cfg: dict[str, Any] = {
        **(dict(checker_options) if isinstance(checker_options, Mapping) else {}),
        **checker_kwargs,
    }
    model_cfg["auto_probe"] = bool(auto_probe or model_cfg.get("auto_probe", False))
    v_opts = {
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
        "max_attempts": max_attempts,
        "protect_catalogs": protect_catalogs,
        "target_files": target_files,
        "target_file_context": target_ctx,
        "drafter_callback": drafter_callback,
        "checker_loop_runner": checker_loop_runner,
        "dry_run": dry_run,
        "model_cfg": model_cfg,
    }
    verifier: VerificationRunner = verification_runner or run_dogfood_verification
    state = _run_attempt_loop(
        run_cfg, lambda changed: verifier(root, changed_files=changed, **v_opts)
    )
    if state["outcome"] != "verified":
        is_blocked = state["outcome"] == "blocked"
        detail = "; ".join(state.get("violations", ()))
        msg = (
            f"Candidate patch blocked by workspace boundary policy: {detail}"
            if is_blocked
            else f"Self-repair cap reached after {max_attempts} attempt(s); workspace rolled back."
        )
        halt_kw = {
            "verification": state["last_verification"],
            "dry_run": dry_run,
            "rolled_back": not is_blocked,
        }
        return _build_result(
            "blocked" if is_blocked else "exhausted",
            msg,
            state["attempts"],
            max_attempts,
            **halt_kw,
        )
    return _finalize_with_checker(state, run_cfg)


__all__ = [
    "DEFAULT_HARNESS_ID",
    "DEFAULT_RESILIENCE_CATALOG_PATH",
    "CheckerLoopRunner",
    "DrafterCallback",
    "VerificationRunner",
    "resolve_dogfood_retry_cap",
    "run_dogfood_builder_loop",
]
