"""Fail-closed publish of one checker-approved planned catalog batch."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from adapters.ingest_parts.contract_export import write_ingestion_contract

from .gdoc_stamp import stamp_hopper_document
from .ledger import record_publish_url
from .publish_git import (
    CommandRunner,
    branch_name,
    checkout_branch,
    commit_push_pr,
    create_branch,
    default_apply,
    default_gates,
    restore_uncommitted,
    run_command,
)

ApplyFn = Callable[[Mapping[str, Any], Path], Mapping[str, Any]]
ExportFn = Callable[[Path], Path]
GateFn = Callable[[Path], tuple[int, str]]
StampFn = Callable[..., str]
Notice = Callable[[str], None]


@dataclass(frozen=True)
class PublishHooks:
    """Injectable command, ingest, gate, and stamp hooks for one publish run."""

    run_command: CommandRunner | None = None
    apply_batch: ApplyFn | None = None
    export_contract: ExportFn | None = None
    run_gates: GateFn | None = None
    stamp_doc: StampFn | None = None
    clock: Callable[[], datetime] | None = None


@dataclass(frozen=True)
class PublishJob:
    """Inputs for publishing one approved batch."""

    workspace: Path
    batch: Mapping[str, Any]
    rows: Sequence[Mapping[str, Any]]
    run_id: str
    ledger_path: Path
    hooks: PublishHooks
    notice: Notice
    environ: Mapping[str, str]


@dataclass(frozen=True)
class _Outcome:
    """Pull-request URL or the plain-English hold message."""

    pr_url: str = ""
    message: str = ""


def publish_ready_batch(  # noqa: PLR0913
    *,
    publish: bool,
    catalog: Mapping[str, Any] | None,
    rows: Sequence[Mapping[str, Any]],
    run_id: str,
    ledger_path: Path,
    workspace: Path,
    hooks: PublishHooks | None,
    notice: Notice,
    environ: Mapping[str, str],
) -> dict[str, Any]:
    """Publish an approved batch, or return a hold/idle report."""
    if not publish:
        return {}
    batch = catalog.get("batch") if isinstance(catalog, Mapping) else None
    approved = (
        isinstance(catalog, Mapping)
        and bool(catalog.get("staged"))
        and catalog.get("checker_verdict") == "approved"
        and isinstance(batch, Mapping)
    )
    if not approved or not isinstance(batch, Mapping):
        return _waiting_report(rows)
    job = PublishJob(
        workspace=workspace,
        batch=dict(batch),
        rows=rows,
        run_id=run_id,
        ledger_path=ledger_path,
        hooks=hooks or PublishHooks(),
        notice=notice,
        environ=environ,
    )
    return publish_approved_batch(job)


def publish_approved_batch(job: PublishJob) -> dict[str, Any]:
    """Apply, gate, commit, and open a pull request, restoring the tree on a hold."""
    run = job.hooks.run_command or run_command
    blocked = _preflight(run, job.workspace)
    if blocked:
        return blocked
    feature = branch_name(job.hooks.clock)
    original = create_branch(run, job.workspace, feature)
    if not original:
        return _held("Publish is waiting on a fresh hopper branch from the current HEAD.")
    outcome = _mutate_and_verify(job, run, original, feature)
    if not outcome.pr_url:
        return _held(outcome.message)
    record_publish_url(job.ledger_path, job.run_id, outcome.pr_url)
    _stamp(job, outcome.pr_url)
    return _opened(outcome.pr_url)


def _mutate_and_verify(
    job: PublishJob,
    run: CommandRunner,
    original: str,
    feature: str,
) -> _Outcome:
    """Apply the batch, run gates, and open the pull request."""
    if not _apply_tree(job):
        restore_uncommitted(run, job.workspace, original, feature)
        return _Outcome(message="Publish is waiting on a catalog write that passes ingest.")
    code, _text = _gates(job)
    if code != 0:
        restore_uncommitted(run, job.workspace, original, feature)
        message = (
            "Deterministic gates held this batch. The working tree is back on the original branch."
        )
        return _Outcome(message=message)
    pr_url, pushed = commit_push_pr(run, job.workspace, feature, job.rows)
    if pr_url:
        checkout_branch(run, job.workspace, original)
        return _Outcome(pr_url=pr_url)
    if pushed:
        checkout_branch(run, job.workspace, original)
    else:
        restore_uncommitted(run, job.workspace, original, feature)
    message = (
        "Publish is waiting on a GitHub pull request. "
        "The working tree is back on the original branch."
    )
    return _Outcome(message=message)


def _preflight(run: CommandRunner, workspace: Path) -> dict[str, Any] | None:
    """Hold publish until the working tree is clean and gh is available."""
    code, out, _err = run(("git", "status", "--porcelain"), workspace)
    if code != 0:
        return _held("Publish is waiting on a readable Git working tree.")
    if out.strip():
        return _held(
            "Publish runs from a clean working tree so the hopper branch carries "
            "the staged catalog batch."
        )
    code, _out, _err = run(("gh", "--version"), workspace)
    if code != 0:
        return _held(
            "Publish is waiting on the GitHub CLI. Install gh, sign in, "
            "and rerun triage with --publish."
        )
    return None


def _apply_tree(job: PublishJob) -> bool:
    """Write the planned batch and refresh the ingestion contract."""
    apply_batch = job.hooks.apply_batch or default_apply
    export_contract = job.hooks.export_contract or write_ingestion_contract
    try:
        report = apply_batch(job.batch, job.workspace)
        if not isinstance(report, Mapping) or report.get("status") != "applied":
            return False
        export_contract(job.workspace)
    except (OSError, ValueError, RuntimeError, TypeError):
        return False
    return True


def _gates(job: PublishJob) -> tuple[int, str]:
    """Run deterministic gates through the hook or the local interpreter."""
    runner = job.hooks.run_gates or default_gates
    try:
        return runner(job.workspace)
    except OSError as exc:
        return 1, type(exc).__name__


def _stamp(job: PublishJob, pr_url: str) -> None:
    """Record the pull request on the hopper document when credentials are present."""
    stamper = job.hooks.stamp_doc or stamp_hopper_document
    try:
        stamper(job.environ, job.workspace, job.rows, pr_url, job.notice)
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        job.notice(f"Hopper stamp is waiting on a Docs update ({type(exc).__name__}).")


def _waiting_report(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Hold publish when catalog ideas are present and leave other runs idle."""
    if any(row.get("bucket") == "mprovenai_catalog" for row in rows):
        return _held(
            "The checker held this batch. Catalogs stay unchanged until a later approved pass."
        )
    return {
        "publish_status": "idle",
        "summary": "Classified the selected ideas and recorded them in the triage ledger.",
    }


def _held(summary: str) -> dict[str, Any]:
    """Return a publish hold that leaves catalogs on the original branch."""
    return {
        "status": "held",
        "dry_run": True,
        "catalogs_mutated": False,
        "pr_url": "",
        "publish_status": "held",
        "summary": summary,
    }


def _opened(pr_url: str) -> dict[str, Any]:
    """Return the report for an opened pull request."""
    return {
        "status": "completed",
        "dry_run": False,
        "catalogs_mutated": False,
        "pr_url": pr_url,
        "publish_status": "opened",
        "summary": f"Opened {pr_url} with the approved planned batch.",
    }
