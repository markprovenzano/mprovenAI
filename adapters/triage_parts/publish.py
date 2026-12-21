"""Fail-closed publish of one checker-approved planned catalog batch."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from adapters.ingest_parts.contract_export import write_ingestion_contract

from .attribution import attribute_written_cards
from .gdoc_cleanup import remove_published_hopper_cards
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
    default_pre_pr_check,
    parse_gate_failure_output,
    restore_uncommitted,
    run_command,
    stage_catalog_diff,
)

ApplyFn = Callable[[Mapping[str, Any], Path], Mapping[str, Any]]
ExportFn = Callable[[Path], Path]
GateFn = Callable[[Path], tuple[int, str]]
StampFn = Callable[..., str]
CleanupFn = Callable[..., str]
Notice = Callable[[str], None]


@dataclass(frozen=True)
class PublishHooks:
    """Injectable command, ingest, gate, pre-PR check, stamp, and cleanup hooks."""

    run_command: CommandRunner | None = None
    apply_batch: ApplyFn | None = None
    export_contract: ExportFn | None = None
    run_gates: GateFn | None = None
    pre_pr_check: GateFn | None = None
    stamp_doc: StampFn | None = None
    cleanup_doc: CleanupFn | None = None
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
    keep_hopper_cards: bool = False
    participants: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class _Outcome:
    """Pull-request URL or the plain-English hold message and gate diagnostics."""

    pr_url: str = ""
    message: str = ""
    failing_gate_ids: tuple[str, ...] = ()
    gate_failure_lines: tuple[str, ...] = ()
    written_titles: tuple[str, ...] = ()
    omitted_titles: tuple[str, ...] = ()
    written_entry_ids: tuple[str, ...] = ()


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
    keep_hopper_cards: bool = False,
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
    participants = (
        catalog.get("participants")
        if isinstance(catalog, Mapping) and isinstance(catalog.get("participants"), Mapping)
        else None
    )
    job = PublishJob(
        workspace=workspace,
        batch=dict(batch),
        rows=rows,
        run_id=run_id,
        ledger_path=ledger_path,
        hooks=hooks or PublishHooks(),
        notice=notice,
        environ=environ,
        keep_hopper_cards=keep_hopper_cards,
        participants=participants,
    )
    return publish_approved_batch(job)


def publish_approved_batch(job: PublishJob) -> dict[str, Any]:
    """Apply, gate, pre-PR check, commit, and open a PR, restoring the tree on a hold."""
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
        return _held(
            outcome.message,
            failing_gate_ids=outcome.failing_gate_ids,
            gate_failure_lines=outcome.gate_failure_lines,
        )
    record_publish_url(
        job.ledger_path,
        job.run_id,
        outcome.pr_url,
        published_titles=outcome.written_titles,
    )
    _stamp(job, outcome.pr_url)
    cleanup_status = "kept" if job.keep_hopper_cards else _cleanup(job, outcome.written_titles)
    return _opened(
        outcome.pr_url,
        hopper_cleanup=cleanup_status,
        written_titles=outcome.written_titles,
        omitted_titles=outcome.omitted_titles,
        written_entry_ids=outcome.written_entry_ids,
    )


def _gate_hold(label: str, gate_text: str) -> _Outcome:
    gate_ids, error_lines = parse_gate_failure_output(gate_text)
    gate_note = f" ({', '.join(gate_ids)})" if gate_ids else ""
    message = (
        f"{label} held this batch{gate_note}. The working tree is back on the original branch."
    )
    return _Outcome(
        message=message,
        failing_gate_ids=tuple(gate_ids),
        gate_failure_lines=tuple(error_lines),
    )


def _run_verification_and_stage(
    job: PublishJob, run: CommandRunner
) -> tuple[dict[str, Any] | None, _Outcome | None]:
    """Apply batch, run gates and pre-PR checks, and compute PR-diff card attribution."""
    apply_report = _apply_tree(job)
    if apply_report is None:
        return None, _Outcome(message="Publish is waiting on a catalog write that passes ingest.")
    code, gate_text = _gates(job)
    if code != 0:
        return None, _gate_hold("Deterministic gates", gate_text)
    pre_code, pre_text = _pre_pr_check(job)
    if pre_code != 0:
        return None, _gate_hold("Pre-PR verification", pre_text)
    staged_ok, staged_diff = stage_catalog_diff(run, job.workspace)
    if not staged_ok:
        return None, _Outcome(message="Publish is waiting on staged catalog changes.")
    raw_ids = apply_report.get("accepted_ids")
    accepted_ids = raw_ids if isinstance(raw_ids, list) else None
    attr = attribute_written_cards(
        job.rows, job.batch, accepted_ids=accepted_ids, diff_text=staged_diff
    )
    if not attr["written_entry_ids"]:
        return None, _Outcome(
            message="Publish held because zero catalog entries appeared in the PR diff."
        )
    return attr, None


def _mutate_and_verify(
    job: PublishJob,
    run: CommandRunner,
    original: str,
    feature: str,
) -> _Outcome:
    """Apply the batch, run gates + pre-PR checks, verify PR diff attribution, and open PR."""
    attr, hold_outcome = _run_verification_and_stage(job, run)
    if hold_outcome is not None or attr is None:
        restore_uncommitted(run, job.workspace, original, feature)
        return hold_outcome or _Outcome(message="Publish held before staging.")
    pr_url, pushed = commit_push_pr(
        run,
        job.workspace,
        feature,
        job.rows,
        already_staged=True,
        written_by_title=attr["matched_by_title"],
        participants=job.participants,
    )
    if pr_url:
        checkout_branch(run, job.workspace, original)
        return _Outcome(
            pr_url=pr_url,
            written_titles=tuple(attr["written_titles"]),
            omitted_titles=tuple(attr["omitted_titles"]),
            written_entry_ids=tuple(attr["written_entry_ids"]),
        )
    if pushed:
        checkout_branch(run, job.workspace, original)
    else:
        restore_uncommitted(run, job.workspace, original, feature)
    return _Outcome(
        message=(
            "Publish is waiting on a GitHub pull request. "
            "The working tree is back on the original branch."
        )
    )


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


def _apply_tree(job: PublishJob) -> dict[str, Any] | None:
    """Write the planned batch and refresh the ingestion contract."""
    apply_batch = job.hooks.apply_batch or default_apply
    export_contract = job.hooks.export_contract or write_ingestion_contract
    try:
        report = apply_batch(job.batch, job.workspace)
        if not isinstance(report, Mapping) or report.get("status") != "applied":
            return None
        export_contract(job.workspace)
    except (OSError, ValueError, RuntimeError, TypeError):
        return None
    return dict(report)


def _gates(job: PublishJob) -> tuple[int, str]:
    """Run deterministic gates through the hook or the local interpreter."""
    runner = job.hooks.run_gates or default_gates
    try:
        return runner(job.workspace)
    except OSError as exc:
        return 1, type(exc).__name__


def _pre_pr_check(job: PublishJob) -> tuple[int, str]:
    """Run fast pre-PR checks ahead of pushing a triage publish branch."""
    if job.hooks.pre_pr_check is not None:
        runner = job.hooks.pre_pr_check
    elif job.hooks.run_gates is None:
        runner = default_pre_pr_check
    else:
        return 0, ""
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


def _cleanup(job: PublishJob, written_titles: Sequence[str]) -> str:
    """Remove only published cards whose entries landed in the PR diff."""
    written_rows = [
        row
        for row in job.rows
        if str(row.get("bucket") or "").strip() == "mprovenai_catalog"
        and str(row.get("title") or "").strip() in set(written_titles)
    ]
    if not written_rows:
        return ""
    cleaner = job.hooks.cleanup_doc or remove_published_hopper_cards
    try:
        if job.hooks.cleanup_doc is None:
            return str(
                cleaner(
                    job.environ,
                    job.workspace,
                    written_rows,
                    job.notice,
                    written_titles=written_titles,
                )
                or ""
            )
        return str(cleaner(job.environ, job.workspace, written_rows, job.notice) or "")
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        job.notice(f"Hopper cleanup is waiting on a Docs update ({type(exc).__name__}).")
        return ""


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


def _held(
    summary: str,
    *,
    failing_gate_ids: Sequence[str] = (),
    gate_failure_lines: Sequence[str] = (),
) -> dict[str, Any]:
    """Return a publish hold that leaves catalogs on the original branch."""
    report: dict[str, Any] = {
        "status": "held",
        "dry_run": True,
        "catalogs_mutated": False,
        "pr_url": "",
        "publish_status": "held",
        "summary": summary,
    }
    if failing_gate_ids:
        report["failing_gate_ids"] = list(failing_gate_ids)
    if gate_failure_lines:
        report["gate_failure_lines"] = list(gate_failure_lines)
    return report


def _opened(
    pr_url: str,
    *,
    hopper_cleanup: str = "",
    written_titles: Sequence[str] = (),
    omitted_titles: Sequence[str] = (),
    written_entry_ids: Sequence[str] = (),
) -> dict[str, Any]:
    """Return the report for an opened pull request."""
    report: dict[str, Any] = {
        "status": "completed",
        "dry_run": False,
        "catalogs_mutated": False,
        "pr_url": pr_url,
        "publish_status": "opened",
        "summary": f"Opened {pr_url} with the approved planned batch.",
    }
    if hopper_cleanup:
        report["hopper_cleanup"] = hopper_cleanup
    if written_titles:
        report["published_card_titles"] = list(written_titles)
    if omitted_titles:
        report["omitted_card_titles"] = list(omitted_titles)
    if written_entry_ids:
        report["written_entry_ids"] = list(written_entry_ids)
    return report
