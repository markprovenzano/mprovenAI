"""Headless catalog-driven autonomous dogfood builder loop orchestration.

Coordinates bounded target-file context, catalog drafter failover, confined atomic
patching with snapshot rollback, sandboxed gate/test self-repair retries, and
cross-model diff verification awaiting explicit human approval before Git actions.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.dogfood_parts.context import (
    DEFAULT_MAX_CONTEXT_CHARS,
    collect_target_file_context,
    draft_with_catalog_failover,
)
from adapters.dogfood_parts.external_workspace import (
    build_dogfood_result as _build_result,
)
from adapters.dogfood_parts.external_workspace import (
    merge_supported_checker_kwargs,
    prepare_dogfood_catalog_context,
    record_dogfood_trajectory,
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

DrafterCallback = Callable[[Mapping[str, Any]], Mapping[str, Any]]
VerificationRunner = Callable[..., Mapping[str, Any]]
CheckerLoopRunner = Callable[..., Mapping[str, Any]]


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
    verif = state["last_verification"]
    shared = {
        "verification": verif,
        "dry_run": bool(cfg["dry_run"]),
        "external_workspace": bool(cfg.get("external_workspace", False)),
    }
    max_attempts = cfg["max_attempts"]
    diff_input = (
        f"Goal:\n{str(cfg['task_prompt']).strip()}\n\nChanged files:\n{', '.join(changed)}\n\n"
        f"Verification:\n{verif.get('summary', '')}\n\nUnified diff:\n{diff_text}"
    )
    call_kwargs = merge_supported_checker_kwargs(
        runner,
        {
            "harness_id": cfg["harness_id"],
            "step_name": "dogfood_diff_review",
            "checker_prompt": "Inspect diff and verification summary for mismatches or issues.",
            **cfg["model_cfg"],
        },
        cfg.get("anchored_catalogs", {}),
    )
    try:
        prompt = "Review the verified workspace diff against the atomic slice goal for alignment."
        gate = dict(runner(prompt, diff_input, **call_kwargs))
    except Exception as exc:
        rollback_workspace_snapshot(state.get("snapshot"))
        detail = f"{type(exc).__name__}: {exc}" if str(exc).strip() else type(exc).__name__
        msg = f"Cross-model diff review halted ({detail}); workspace rolled back cleanly."
        return _build_result(
            "blocked", msg, state["attempts"], max_attempts, rolled_back=True, **shared
        )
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
        verdict["agreement_status"],
        changed,
        diff_text,
        state.get("snapshot"),
        dry_run=shared["dry_run"],
    )
    return _build_result(
        status,
        msg,
        state["attempts"],
        max_attempts,
        changed_files=out_files,
        checker_verdict=verdict,
        rolled_back=rolled,
        diff_preview=out_diff,
        **shared,
    )


def _attempt_record(
    idx: int, plan: str, status: str, draft: Mapping[str, Any], **kw: Any
) -> dict[str, Any]:
    """Build one redacted-ready attempt summary record including drafter provenance."""
    raw_att = draft.get("attempted_models")
    attempted = (
        [str(m) for m in raw_att if str(m).strip()]
        if isinstance(raw_att, Sequence) and not isinstance(raw_att, str | bytes)
        else []
    )
    slot_val = draft.get("drafter_slot_id")
    slot = str(slot_val).strip() if isinstance(slot_val, str) and slot_val.strip() else None
    return {
        "attempt": idx,
        "plan": plan,
        "drafter_slot_id": slot,
        "attempted_models": attempted,
        "routing_feedback_applied": bool(draft.get("routing_feedback_applied", False)),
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
    drafter_cb = cfg["drafter_callback"]
    draft_cfg = {**cfg.get("anchored_catalogs", {}), **cfg["model_cfg"]}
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
        draft = drafter_cb(ctx) if drafter_cb else draft_with_catalog_failover(ctx, draft_cfg)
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
            }
        last_verif = verify_fn(patch.changed_files)
        if bool(last_verif.get("passed")):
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
            }
        rollback_workspace_snapshot(patch.snapshot)
        prev_failure = str(last_verif.get("failure_summary", "")).strip()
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
    ctx_report = (
        collect_target_file_context(root, target_files, max_chars=max_context_chars)
        if target_files
        else {"violations": [], "context_text": ""}
    )
    shared = {"dry_run": dry_run, "external_workspace": ext_ws}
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
            "max_attempts": max_attempts,
            "protect_catalogs": protect_catalogs,
            "target_files": target_files,
            "target_file_context": str(ctx_report["context_text"]),
            "drafter_callback": drafter_callback,
            "checker_loop_runner": checker_loop_runner,
            "model_cfg": model_cfg,
            "anchored_catalogs": anchored,
            **shared,
        }
        verifier: VerificationRunner = verification_runner or run_dogfood_verification
        state = _run_attempt_loop(
            run_cfg, lambda changed: verifier(root, changed_files=changed, **v_opts)
        )
        if state["outcome"] != "verified":
            blocked = state["outcome"] == "blocked"
            detail = "; ".join(state.get("violations", ()))
            exhausted_msg = (
                f"Self-repair cap reached after {max_attempts} attempt(s); workspace rolled back."
            )
            msg = (
                f"Candidate patch blocked by workspace boundary policy: {detail}"
                if blocked
                else exhausted_msg
            )
            result = _build_result(
                "blocked" if blocked else "exhausted",
                msg,
                state["attempts"],
                max_attempts,
                verification=state["last_verification"],
                rolled_back=not blocked,
                **shared,
            )
        else:
            result = _finalize_with_checker(state, run_cfg)
    return record_dogfood_trajectory(
        result, trajectory_log_path, harness_id=harness_id, catalog_root=cat_root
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
