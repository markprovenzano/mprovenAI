"""Atomic one-change experiment runner with automatic workspace revert and redacted audit log."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.dogfood_parts.one_change_guard import (
    DEFAULT_ONE_CHANGE_AUDIT_PATH,
    ONE_CHANGE_AUDIT_ENV,
    append_one_change_audit_record,
    resolve_one_change_audit_path,
    validate_single_change_scope,
)
from adapters.dogfood_parts.patcher import apply_patch_set, rollback_workspace_snapshot
from adapters.dogfood_parts.verifier import run_dogfood_verification
from mprovenAI.harness.runtime_policy import redact_payload_values

from .scorecard_diff import generate_scorecard_diff

VerificationCallback = Callable[..., Mapping[str, Any]]
EvalCallback = Callable[[], Mapping[str, Any]]
ClaimCallback = Callable[[Sequence[str], Mapping[str, Any]], Mapping[str, Any]]


@dataclass(frozen=True)
class OneChangeExperimentConfig:
    """Configuration for one isolated single-diff experiment with automatic revert."""

    workspace_root: Path = Path(".")
    experiment_id: str = ""
    change_description: str = ""
    patches: tuple[Any, ...] = ()
    max_files: int = 1
    protect_catalogs: bool = True
    dry_run: bool = False
    audit_log_path: Path | str | None = None
    catalogs_dir: Path | None = None
    max_latency_ms: int | None = None
    max_cost_usd: float | None = None
    max_total_tokens: int | None = None
    baseline: Mapping[str, Any] | None = None
    test_targets: tuple[str, ...] = ()
    scoped_gates: bool = False
    verification_runner: VerificationCallback | None = None
    golden_trajectory_runner: EvalCallback | None = None
    gate_ratchet_runner: EvalCallback | None = None
    benchmark_runner: EvalCallback | None = None
    claim_verifier: ClaimCallback | None = None


def _evaluate_gate_ratchet_report(report: Mapping[str, Any]) -> list[str]:
    """Return hold reasons when shadow-mode gate-ratchet canaries block promotion."""
    status = str(report.get("status") or "").lower()
    decision = str(report.get("promotion_decision") or "").lower()
    held_ids = report.get("held_gate_ids") or ()
    if status in {"held", "failed", "blocked", "error"} or decision == "hold" or held_ids:
        detail = ", ".join(str(x) for x in held_ids) if isinstance(held_ids, Sequence) else ""
        suffix = f" ({detail})" if detail else ""
        return [f"Gate-ratchet canary regression held promotion{suffix}."]
    return []


def _evaluate_golden_report(report: Mapping[str, Any]) -> list[str]:
    """Return regression reasons when golden trajectory evaluation reports failures."""
    if report.get("passed") is False or str(report.get("status") or "").lower() in {
        "failed",
        "blocked",
        "error",
    }:
        failed = report.get("failed_trajectories") or report.get("failed_ids") or ()
        detail = ", ".join(str(x) for x in failed) if isinstance(failed, Sequence) else ""
        suffix = f" ({detail})" if detail else ""
        return [f"Golden trajectory regression detected{suffix}."]
    if int(report.get("failed_count") or 0) > 0:
        return [f"Golden trajectory suite recorded {int(report['failed_count'])} failing trace(s)."]
    return []


def _evaluate_benchmark_report(
    report: Mapping[str, Any], baseline: Mapping[str, Any] | None
) -> tuple[list[str], dict[str, Any] | None]:
    """Check benchmark pass/fail status and optional saved-baseline regressions."""
    reasons: list[str] = []
    if str(report.get("status") or "").lower() in {"failed", "blocked", "halted", "error"}:
        reasons.append(f"Benchmark sweep ended with status {report.get('status')!r}.")
    diff: dict[str, Any] | None = None
    if isinstance(baseline, Mapping):
        diff = generate_scorecard_diff(report, baseline)
        for item in diff.get("regressions") or ():
            reasons.append(f"Benchmark regression: {item}")
    bench = report.get("benchmark")
    if isinstance(bench, Mapping) and str(bench.get("baseline_status") or "") == "regressed":
        for item in bench.get("regressions") or ():
            msg = f"Benchmark regression: {item}"
            if msg not in reasons:
                reasons.append(msg)
    return reasons, diff


def _check_budget_ceilings(
    config: OneChangeExperimentConfig,
    *,
    elapsed_ms: int,
    verif: Mapping[str, Any],
    bench: Mapping[str, Any] | None,
) -> list[str]:
    """Verify measured latency, token usage, and estimated USD spend stay within caps."""
    reasons: list[str] = []
    measured_ms = max(elapsed_ms, int(verif.get("duration_ms") or 0))
    if isinstance(bench, Mapping):
        measured_ms = max(measured_ms, int(bench.get("elapsed_ms") or 0))
    if config.max_latency_ms is not None and measured_ms > int(config.max_latency_ms):
        reasons.append(
            f"Latency ceiling exceeded ({measured_ms}ms > {int(config.max_latency_ms)}ms)."
        )
    budget_snap = bench.get("budget_guardrails") if isinstance(bench, Mapping) else None
    usage = budget_snap.get("usage") if isinstance(budget_snap, Mapping) else {}
    total_tokens = int((usage if isinstance(usage, Mapping) else {}).get("total_tokens_used") or 0)
    est_cost = float((usage if isinstance(usage, Mapping) else {}).get("estimated_cost_usd") or 0.0)
    if config.max_total_tokens is not None and total_tokens > int(config.max_total_tokens):
        reasons.append(f"Token ceiling exceeded ({total_tokens} > {int(config.max_total_tokens)}).")
    if config.max_cost_usd is not None and est_cost > float(config.max_cost_usd):
        reasons.append(
            f"Cost ceiling exceeded (${est_cost:.4f} > ${float(config.max_cost_usd):.4f})."
        )
    return reasons


def _run_verification_checks(
    config: OneChangeExperimentConfig,
    root: Path,
    changed_files: Sequence[str],
    started: float,
) -> tuple[list[str], dict[str, Any], dict[str, Any] | None]:
    """Execute deterministic gates/tests, claims, golden trajectories, benchmarks, and caps."""
    reasons: list[str] = []
    checks: dict[str, Any] = {}
    scorecard_diff: dict[str, Any] | None = None
    verify_fn = config.verification_runner or run_dogfood_verification
    verif = dict(
        verify_fn(
            root,
            changed_files=list(changed_files),
            test_targets=config.test_targets,
            scoped_gates=config.scoped_gates,
        )
    )
    checks["verification"] = verif
    if not verif.get("passed", False):
        summary = str(verif.get("summary") or "Deterministic gates or tests failed.").strip()
        reasons.append(f"Deterministic verification failed: {summary}")
    if config.claim_verifier is not None:
        claim = dict(config.claim_verifier(changed_files, verif))
        checks["claim_verification"] = claim
        if not claim.get("passed", True):
            reasons.append(
                f"Claim verification failed: {claim.get('summary') or 'unverified claim'}."
            )
    if config.golden_trajectory_runner is not None:
        golden = dict(config.golden_trajectory_runner())
        checks["golden_trajectories"] = golden
        reasons.extend(_evaluate_golden_report(golden))
    if config.gate_ratchet_runner is not None:
        ratchet = dict(config.gate_ratchet_runner())
        checks["gate_ratchet_canaries"] = ratchet
        reasons.extend(_evaluate_gate_ratchet_report(ratchet))
    bench: dict[str, Any] | None = None
    if config.benchmark_runner is not None:
        bench = dict(config.benchmark_runner())
        checks["benchmark"] = bench
        bench_reasons, scorecard_diff = _evaluate_benchmark_report(bench, config.baseline)
        reasons.extend(bench_reasons)
    elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
    reasons.extend(_check_budget_ceilings(config, elapsed_ms=elapsed_ms, verif=verif, bench=bench))
    return reasons, checks, scorecard_diff


def _build_audit_payload(  # noqa: PLR0913
    *,
    experiment_id: str,
    description: str,
    status: str,
    reverted: bool,
    changed_files: Sequence[str],
    reasons: Sequence[str],
    elapsed_ms: int,
    diff_preview: str,
    checks: Mapping[str, Any],
    scorecard_diff: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Assemble the redacted one-change experiment report and audit record."""
    return {
        "timestamp_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "experiment_id": experiment_id,
        "change_description": description,
        "status": status,
        "reverted": reverted,
        "changed_files": list(changed_files),
        "regression_reasons": list(reasons),
        "elapsed_ms": max(0, int(elapsed_ms)),
        "diff_preview": diff_preview,
        "checks": dict(checks),
        "scorecard_diff": dict(scorecard_diff) if isinstance(scorecard_diff, Mapping) else None,
        "catalogs_mutated": False,
        "approval_required": True,
    }


def _finalize_experiment(
    payload: dict[str, Any],
    config: OneChangeExperimentConfig,
    root: Path,
) -> dict[str, Any]:
    """Redact payload and persist the audit record outside ``catalogs/`` when configured."""
    redacted = dict(redact_payload_values(payload, redact_pii=True))
    audit_path = resolve_one_change_audit_path(config.audit_log_path, workspace_root=root)
    written = append_one_change_audit_record(redacted, audit_path, catalogs_dir=config.catalogs_dir)
    redacted["audit_log_path"] = written
    return redacted


def _finish(  # noqa: PLR0913
    config: OneChangeExperimentConfig,
    root: Path,
    exp_id: str,
    started: float,
    *,
    status: str,
    reverted: bool,
    changed_files: Sequence[str] = (),
    reasons: Sequence[str] = (),
    diff_preview: str = "",
    checks: Mapping[str, Any] | None = None,
    scorecard_diff: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    payload = _build_audit_payload(
        experiment_id=exp_id,
        description=config.change_description,
        status=status,
        reverted=reverted,
        changed_files=changed_files,
        reasons=reasons,
        elapsed_ms=int((time.monotonic() - started) * 1000),
        diff_preview=diff_preview,
        checks=checks or {},
        scorecard_diff=scorecard_diff,
    )
    return _finalize_experiment(payload, config, root)


def run_one_change_experiment(config: OneChangeExperimentConfig) -> dict[str, Any]:
    """Snapshot workspace, apply one isolated change, verify, and auto-revert on regression."""
    root = Path(config.workspace_root)
    exp_id = config.experiment_id.strip() or f"exp-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"
    started = time.monotonic()
    ok_scope, _paths, scope_err = validate_single_change_scope(
        config.patches, max_files=config.max_files
    )
    if not ok_scope:
        return _finish(
            config,
            root,
            exp_id,
            started,
            status="blocked",
            reverted=False,
            reasons=[scope_err or "Single-change scope validation failed."],
        )
    patch = apply_patch_set(root, config.patches, protect_catalogs=config.protect_catalogs)
    if not patch.applied:
        return _finish(
            config,
            root,
            exp_id,
            started,
            status="blocked",
            reverted=False,
            reasons=list(patch.violations),
        )
    try:
        reasons, checks, scorecard_diff = _run_verification_checks(
            config, root, patch.changed_files, started
        )
    except Exception as exc:
        rollback_workspace_snapshot(patch.snapshot)
        return _finish(
            config,
            root,
            exp_id,
            started,
            status="reverted",
            reverted=True,
            reasons=[f"Verification exception triggered automatic revert ({type(exc).__name__})."],
            diff_preview=patch.diff_summary,
        )
    if reasons:
        rollback_workspace_snapshot(patch.snapshot)
        return _finish(
            config,
            root,
            exp_id,
            started,
            status="reverted",
            reverted=True,
            reasons=reasons,
            diff_preview=patch.diff_summary,
            checks=checks,
            scorecard_diff=scorecard_diff,
        )
    if config.dry_run:
        rollback_workspace_snapshot(patch.snapshot)
    return _finish(
        config,
        root,
        exp_id,
        started,
        status="verified_dry_run" if config.dry_run else "verified",
        reverted=bool(config.dry_run),
        changed_files=patch.changed_files,
        diff_preview=patch.diff_summary,
        checks=checks,
        scorecard_diff=scorecard_diff,
    )


__all__ = [
    "DEFAULT_ONE_CHANGE_AUDIT_PATH",
    "ONE_CHANGE_AUDIT_ENV",
    "OneChangeExperimentConfig",
    "append_one_change_audit_record",
    "resolve_one_change_audit_path",
    "run_one_change_experiment",
    "validate_single_change_scope",
]
