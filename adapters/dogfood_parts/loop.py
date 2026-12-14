"""Headless catalog-driven autonomous dogfood builder loop orchestration.

Coordinates bounded plan/patch drafting, workspace-confined atomic patching with
snapshot rollback, sandboxed zero-token gate and unit-test self-repair retries,
and cross-model diff verification via ``run_drafter_checker_gate_loop`` while
always requiring explicit human approval ahead of Git commit, push, or PR steps.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.dogfood_parts.patcher import apply_patch_set, rollback_workspace_snapshot
from adapters.dogfood_parts.verifier import (
    DEFAULT_HARNESS_ID,
    DEFAULT_RESILIENCE_CATALOG_PATH,
    _load_catalog,
    resolve_dogfood_retry_cap,
    run_dogfood_verification,
)
from adapters.model_check import (
    DEFAULT_MODELS_CATALOG_PATH,
    DEFAULT_ROUTERS_CATALOG_PATH,
    DEFAULT_SECRETS_CATALOG_PATH,
    resolve_drafter_and_checker_slots,
    run_drafter_checker_gate_loop,
    run_model_check,
)
from adapters.sandbox import SandboxPolicy, SandboxProcessRunner
from mprovenAI.harness.runtime_policy import redact_payload_values

DrafterCallback = Callable[[Mapping[str, Any]], Mapping[str, Any]]
VerificationRunner = Callable[..., Mapping[str, Any]]
CheckerLoopRunner = Callable[..., Mapping[str, Any]]

_SLOT_KEYS = (
    "drafter_slot_id",
    "checker_slot_id",
    "model_capabilities",
    "onboarding_profiles",
    "goal",
    "checker_goal",
    "usage_snapshot",
)
_CHECK_KEYS = (
    "model_capabilities",
    "onboarding_profiles",
    "secret_resolver",
    "http_transport",
    "probe_transport",
)


def _draft_with_catalog_model(ctx: Mapping[str, Any], cfg: Mapping[str, Any]) -> Mapping[str, Any]:
    """Draft candidate plan and patches using a dynamically routed catalog model slot."""
    models = _load_catalog(cfg.get("models_catalog"), DEFAULT_MODELS_CATALOG_PATH)
    routers = _load_catalog(cfg.get("routers_catalog"), DEFAULT_ROUTERS_CATALOG_PATH) or None
    secrets = _load_catalog(cfg.get("secrets_catalog"), DEFAULT_SECRETS_CATALOG_PATH) or None
    slot_args: dict[str, Any] = {k: cfg.get(k) for k in _SLOT_KEYS}
    slot, _, _ = resolve_drafter_and_checker_slots(
        models_catalog=models,
        routers_catalog=routers,
        allowed_model_statuses=cfg.get("allowed_model_statuses", ("active", "planned")),
        prefer_distinct_checker=bool(cfg.get("prefer_distinct_checker", True)),
        **slot_args,
    )
    parts = [f"Task:\n{ctx['task']}", f"Attempt: {ctx['attempt']}/{ctx['max_attempts']}"]
    if prev := str(ctx.get("previous_failure_summary", "")).strip():
        parts.append(f"Previous deterministic verification summary to repair:\n{prev}")
    ovr = cfg["drafter_overrides"] if isinstance(cfg.get("drafter_overrides"), Mapping) else {}
    call_args: dict[str, Any] = {
        "models_catalog": models,
        "secrets_catalog": secrets,
        "expect_json": True,
        "probe_first": bool(cfg.get("probe_first", False)),
        "environment": str(cfg.get("environment", "local")),
        **{f"{k}_override": ovr.get(k) for k in ("endpoint_url", "upstream_model", "secret_ref")},
        **{k: cfg.get(k) for k in _CHECK_KEYS},
    }
    report = run_model_check(
        slot,
        "Emit JSON {'plan': str, 'patches': [{'path', 'action', 'content'}]} for the slice.",
        "\n\n".join(parts),
        role="drafter",
        **call_args,
    )
    if report.get("status") != "ok":
        return {"error": str(report.get("error", {}).get("message", "drafter failed"))}
    parsed = report.get("parsed_json")
    return parsed if isinstance(parsed, Mapping) else {"error": "drafter emitted non-JSON output"}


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
        "rolled_back": bool(extra.get("rolled_back", False)),
        "max_attempts": max_attempts,
        "diff_preview": str(extra.get("diff_preview", "")),
    }
    return dict(redact_payload_values(payload, redact_pii=True))


def _finalize_with_checker(  # noqa: PLR0913
    task_prompt: str,
    harness_id: str,
    state: Mapping[str, Any],
    max_attempts: int,
    *,
    checker_loop_runner: CheckerLoopRunner | None,
    model_cfg: Mapping[str, Any],
) -> dict[str, Any]:
    """Delegate cross-model diff verification to ``run_drafter_checker_gate_loop``."""
    runner: CheckerLoopRunner = run_drafter_checker_gate_loop
    if checker_loop_runner is not None:
        runner = checker_loop_runner
    changed, diff_text = state["changed_files"], str(state["diff_summary"])
    verif = state["last_verification"]
    diff_input = (
        f"Goal:\n{task_prompt.strip()}\n\nChanged files:\n{', '.join(changed)}\n\n"
        f"Verification:\n{verif.get('summary', '')}\n\nUnified diff:\n{diff_text}"
    )
    gate = dict(
        runner(
            "Review the verified workspace diff against the atomic slice goal for alignment.",
            diff_input,
            harness_id=harness_id,
            step_name="dogfood_diff_review",
            checker_prompt="Inspect the diff and verification summary for mismatches or issues.",
            **model_cfg,
        )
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
    agreement = verdict["agreement_status"]
    if agreement == "agreed":
        msg = f"Patch verified ({len(changed)} file(s)); awaiting explicit human approval."
        status, rolled, out_files, out_diff = "ready_for_approval", False, changed, diff_text
    elif agreement == "disagreement_flagged":
        msg = "Deterministic checks passed; diff review flagged disagreement for human review."
        status, rolled, out_files, out_diff = "disagreement_flagged", False, changed, diff_text
    else:
        rollback_workspace_snapshot(state.get("snapshot"))
        msg = "Cross-model diff review blocked the candidate patch; workspace rolled back."
        status, rolled, out_files, out_diff = "blocked", True, [], ""
    return _build_result(
        status,
        msg,
        state["attempts"],
        max_attempts,
        changed_files=out_files,
        verification=verif,
        checker_verdict=verdict,
        rolled_back=rolled,
        diff_preview=out_diff,
    )


def _run_attempt_loop(  # noqa: PLR0913
    task_prompt: str,
    root: Path,
    *,
    max_attempts: int,
    protect_catalogs: bool,
    drafter_callback: DrafterCallback | None,
    model_cfg: Mapping[str, Any],
    verify_fn: Callable[[Sequence[str]], Mapping[str, Any]],
) -> dict[str, Any]:
    """Execute bounded draft, confined patch, verify, and rollback-on-failure attempts."""
    attempts: list[dict[str, Any]] = []
    prev_failure, last_verif = "", None

    def _rec(idx: int, plan: str, status: str, **kw: Any) -> dict[str, Any]:
        return {
            "attempt": idx,
            "plan": plan,
            "patch_applied": bool(kw.get("applied", False)),
            "changed_files": list(kw.get("changed", ())),
            "policy_violations": list(kw.get("violations", ())),
            "verification_status": status,
            "failure_summary": str(kw.get("failure", "")),
            "rolled_back": bool(kw.get("rolled_back", False)),
        }

    for idx in range(1, max_attempts + 1):
        ctx = {
            "task": task_prompt,
            "attempt": idx,
            "max_attempts": max_attempts,
            "workspace_root": str(root),
            "previous_failure_summary": prev_failure,
        }
        draft = (
            drafter_callback(ctx) if drafter_callback else _draft_with_catalog_model(ctx, model_cfg)
        )
        plan = str(draft.get("plan", "")).strip()
        if draft.get("error"):
            prev_failure = str(draft["error"]).strip()
            attempts.append(_rec(idx, plan, "draft_error", failure=prev_failure))
            continue
        patch = apply_patch_set(root, draft.get("patches", ()), protect_catalogs=protect_catalogs)
        if not patch.applied:
            detail = "; ".join(patch.violations)
            attempts.append(
                _rec(idx, plan, "patch_blocked", violations=patch.violations, failure=detail)
            )
            return {
                "outcome": "blocked",
                "attempts": attempts,
                "violations": list(patch.violations),
                "last_verification": last_verif,
            }
        verif = verify_fn(patch.changed_files)
        last_verif = verif
        if bool(verif.get("passed")):
            attempts.append(_rec(idx, plan, "passed", applied=True, changed=patch.changed_files))
            return {
                "outcome": "verified",
                "attempts": attempts,
                "snapshot": patch.snapshot,
                "changed_files": list(patch.changed_files),
                "diff_summary": patch.diff_summary,
                "last_verification": verif,
            }
        rollback_workspace_snapshot(patch.snapshot)
        prev_failure = str(verif.get("failure_summary", "")).strip()
        attempts.append(
            _rec(
                idx,
                plan,
                str(verif.get("status", "failed")),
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
    test_targets: Sequence[str] = (),
    scoped_gates: bool = False,
    max_retries: int | None = None,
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
    model_cfg = {
        **(dict(checker_options) if isinstance(checker_options, Mapping) else {}),
        **checker_kwargs,
    }
    v_opts = {
        **(dict(verification_options) if isinstance(verification_options, Mapping) else {}),
        "sandbox_policy": sandbox_policy,
        "test_targets": test_targets,
        "scoped_gates": scoped_gates,
        "process_runner": process_runner,
    }
    verifier: VerificationRunner = run_dogfood_verification
    if verification_runner is not None:
        verifier = verification_runner
    state = _run_attempt_loop(
        task_prompt,
        root,
        max_attempts=max_attempts,
        protect_catalogs=protect_catalogs,
        drafter_callback=drafter_callback,
        model_cfg=model_cfg,
        verify_fn=lambda changed: verifier(root, changed_files=changed, **v_opts),
    )
    if state["outcome"] != "verified":
        is_blocked = state["outcome"] == "blocked"
        detail = "; ".join(state.get("violations", ()))
        msg = (
            f"Candidate patch blocked by workspace boundary policy: {detail}"
            if is_blocked
            else f"Self-repair cap reached after {max_attempts} attempt(s); workspace rolled back."
        )
        return _build_result(
            "blocked" if is_blocked else "exhausted",
            msg,
            state["attempts"],
            max_attempts,
            verification=state["last_verification"],
            rolled_back=not is_blocked,
        )
    return _finalize_with_checker(
        task_prompt,
        harness_id,
        state,
        max_attempts,
        checker_loop_runner=checker_loop_runner,
        model_cfg=model_cfg,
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
