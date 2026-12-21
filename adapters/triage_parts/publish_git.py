"""Git and GitHub commands for a fail-closed hopper publish."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.ingest_parts.pipeline import ingest_candidate_batch
from adapters.model_check_parts.reviewer_routing import format_participants_markdown
from mprovenAI.harness.runtime_policy import redact_sensitive_text

REPO = "markprovenzano/mprovenAI"
CommandRunner = Callable[[Sequence[str], Path], tuple[int, str, str]]
_GATE_HIT_RE = re.compile(r"^(?:HIT|FAIL|FAILURE_CONTEXT|ERROR)\s+([A-Za-z0-9_.-]+)")
_MAX_GATE_ERROR_LINES = 12
_PRE_PR_TEST_TARGETS: tuple[str, ...] = (
    "tests/test_modular_catalog_ingestion.py",
    "tests/test_catalog_normalization.py",
)
_BUCKET_LABELS = {
    "mprovenai_catalog": "Added",
    "mprovenai_roadmap": "Roadmap",
    "external_ideas": "External",
    "skip": "Already recorded",
}


def summarize_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    written_by_title: Mapping[str, str] | None = None,
    participants: Mapping[str, Any] | None = None,
) -> str:
    """Render a plain-English added-versus-recorded pull request body with review panel."""
    lines = ["## Summary", "", "Checker-approved planned entries are ready for review.", ""]
    for row in rows:
        bucket = str(row.get("bucket") or "")
        title = str(row.get("title") or "idea").strip() or "idea"
        if bucket == "mprovenai_catalog" and written_by_title is not None:
            if entry_id := written_by_title.get(title):
                lines.append(f"- Added: {title} (`{entry_id}`)")
            else:
                lines.append(f"- Held (omitted from diff): {title}")
            continue
        label = _BUCKET_LABELS.get(bucket, "Recorded")
        lines.append(f"- {label}: {title}")
    lines.extend(format_participants_markdown(participants))
    return "\n".join(lines) + "\n"


def _prepend_venv_scripts_path(env: dict[str, str]) -> dict[str, str]:
    """Prepend the active Python executable directory so pre-commit/hooks work unactivated."""
    bin_dir = str(Path(sys.executable).parent)
    existing = env.get("PATH", "")
    parts = [p for p in existing.split(os.pathsep) if p]
    if not parts or os.path.normcase(parts[0]) != os.path.normcase(bin_dir):
        env["PATH"] = os.pathsep.join([bin_dir, *parts]) if parts else bin_dir
    return env


def _run_proc(
    argv: Sequence[str], cwd: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def run_command(argv: Sequence[str], cwd: Path) -> tuple[int, str, str]:
    """Run one git or gh command with prompts disabled and active venv Scripts on PATH."""
    env = _prepend_venv_scripts_path(os.environ.copy())
    env.update({"GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"})
    proc = _run_proc(argv, cwd, env)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def default_apply(batch: Mapping[str, Any], workspace: Path) -> Mapping[str, Any]:
    """Persist accepted planned entries through the ingest pipeline."""
    return ingest_candidate_batch(batch, workspace_root=workspace, source="manual", apply=True)


def parse_gate_failure_output(raw_text: str) -> tuple[list[str], list[str]]:
    """Extract unique failing gate IDs and redacted error summary lines from ``run_gates``."""
    gate_ids: list[str] = []
    error_lines: list[str] = []
    fallback_lines: list[str] = []
    for raw_line in raw_text.splitlines():
        clean = redact_sensitive_text(raw_line.strip(), redact_pii=True)
        if not clean or clean.startswith(("PASS ", "ADVISORY ", "WARN ", "CHECK_PLAN ")):
            continue
        match = _GATE_HIT_RE.match(clean)
        if match:
            gid = match.group(1).rstrip(":")
            if gid and gid not in gate_ids:
                gate_ids.append(gid)
            if len(error_lines) < _MAX_GATE_ERROR_LINES:
                error_lines.append(clean)
        else:
            fallback_lines.append(clean)
    if not error_lines and fallback_lines:
        error_lines = fallback_lines[-_MAX_GATE_ERROR_LINES:]
    return gate_ids, error_lines


def _scrubbed_python_env() -> dict[str, str]:
    env = _prepend_venv_scripts_path(
        {k: v for k, v in os.environ.items() if not k.upper().startswith("MPROVENAI_")}
    )
    env["PYTHONUTF8"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(["src", env.get("PYTHONPATH", "")]).strip(os.pathsep)
    return env


def _run_py(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return _run_proc([sys.executable, *argv], cwd, _scrubbed_python_env())


def default_gates(workspace: Path) -> tuple[int, str]:
    """Run ``python -m mprovenAI.harness.run_gates`` in ``workspace``."""
    proc = _run_py(["-m", "mprovenAI.harness.run_gates"], workspace)
    output = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    non_pass = [line for line in output.splitlines() if not line.strip().startswith("PASS ")]
    return proc.returncode, ("\n".join(non_pass).strip() or output)[-6000:]


def default_pre_pr_check(workspace: Path) -> tuple[int, str]:
    """Run fast catalog ingestion and normalization unit tests ahead of pushing a triage PR."""
    targets = [t for t in _PRE_PR_TEST_TARGETS if (workspace / t).is_file()]
    if not targets:
        return 0, ""
    proc = _run_py(["-m", "unittest", "-q", *targets], workspace)
    return proc.returncode, f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()[-6000:]


def stage_catalog_diff(run: CommandRunner, workspace: Path) -> tuple[bool, str]:
    """Stage catalog and contract updates and return ``(ok, staged_catalogs_diff)``."""
    if not _ok(run(("git", "add", "--", "catalogs", "docs/INGESTION_CONTRACT.md"), workspace)):
        return False, ""
    code, diff_out, _err = run(("git", "diff", "--cached", "--", "catalogs"), workspace)
    if code != 0:
        return False, ""
    return True, diff_out


_MAX_ERROR_TAIL_CHARS = 360


@dataclass(frozen=True)
class PublishGitResult:
    """Outcome and redacted failure diagnostics for commit, push, and PR creation."""

    pr_url: str = ""
    pushed: bool = False
    failed_step: str = ""
    error_tail: str = ""


def _extract_error_tail(stdout: str, stderr: str, max_chars: int = _MAX_ERROR_TAIL_CHARS) -> str:
    """Return a compact, secret/PII-redacted stderr (or stdout fallback) diagnostic tail."""
    if not (raw := stderr.strip() or stdout.strip()):
        return ""
    joined = " | ".join([line.strip() for line in raw.splitlines() if line.strip()][-4:])
    redacted = redact_sensitive_text(joined, redact_pii=True).strip()
    return redacted if len(redacted) <= max_chars else f"...{redacted[-(max_chars - 3) :].lstrip()}"


def _commit_failure_step(stdout: str, stderr: str) -> str:
    combined = f"{stdout}\n{stderr}".lower()
    return "pre-commit" if ("pre-commit" in combined or "hook" in combined) else "git commit"


def format_publish_git_hold_message(result: PublishGitResult) -> str:
    """Render a specific plain-English hold summary naming the failing step and error tail."""
    step = result.failed_step or "gh pr create"
    detail = f": {result.error_tail.strip()}" if result.error_tail.strip() else ""
    return f"Publish held during {step}{detail}. The working tree is back on the original branch."


def commit_push_pr_detailed(  # noqa: PLR0913
    run: CommandRunner,
    workspace: Path,
    branch: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    already_staged: bool = False,
    written_by_title: Mapping[str, str] | None = None,
    participants: Mapping[str, Any] | None = None,
) -> PublishGitResult:
    """Commit, push, and open a PR, returning the exact failing step and redacted stderr tail."""
    message = (
        "feat: ingest planned hopper ideas\n\n"
        "Stage checker-approved planned catalog entries from idea triage.\n"
    )
    if not already_staged:
        code, out, err = run(
            ("git", "add", "--", "catalogs", "docs/INGESTION_CONTRACT.md"), workspace
        )
        if code != 0:
            return PublishGitResult(failed_step="git add", error_tail=_extract_error_tail(out, err))
    code, out, err = run(("git", "commit", "-m", message), workspace)
    if code != 0:
        return PublishGitResult(
            failed_step=_commit_failure_step(out, err),
            error_tail=_extract_error_tail(out, err),
        )
    code, out, err = run(("git", "push", "-u", "origin", "HEAD"), workspace)
    if code != 0:
        return PublishGitResult(failed_step="git push", error_tail=_extract_error_tail(out, err))
    code, out, err = run(
        _pr_argv(branch, rows, written_by_title=written_by_title, participants=participants),
        workspace,
    )
    if code != 0:
        return PublishGitResult(
            pushed=True,
            failed_step="gh pr create",
            error_tail=_extract_error_tail(out, err),
        )
    url = _pr_url(out)
    if not url:
        return PublishGitResult(
            pushed=True,
            failed_step="gh pr create",
            error_tail=_extract_error_tail(out, err)
            or "gh pr create returned zero pull request URL",
        )
    return PublishGitResult(pr_url=url, pushed=True)


def commit_push_pr(  # noqa: PLR0913
    run: CommandRunner,
    workspace: Path,
    branch: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    already_staged: bool = False,
    written_by_title: Mapping[str, str] | None = None,
    participants: Mapping[str, Any] | None = None,
) -> tuple[str, bool]:
    """Commit the catalog update, push it, and open the pull request."""
    res = commit_push_pr_detailed(
        run,
        workspace,
        branch,
        rows,
        already_staged=already_staged,
        written_by_title=written_by_title,
        participants=participants,
    )
    return res.pr_url, res.pushed


def create_branch(run: CommandRunner, workspace: Path, branch: str) -> str:
    """Create ``branch`` from the current named HEAD and return that branch name."""
    code, out, _err = run(("git", "rev-parse", "--abbrev-ref", "HEAD"), workspace)
    original = out.strip()
    if code != 0 or not original or original == "HEAD":
        return ""
    code, _out, _err = run(("git", "checkout", "-b", branch), workspace)
    if code != 0:
        return ""
    return original


def restore_uncommitted(run: CommandRunner, workspace: Path, original: str, branch: str) -> None:
    """Return the working tree to ``original`` and drop the local hopper branch."""
    run(("git", "reset", "--", "catalogs", "docs/INGESTION_CONTRACT.md"), workspace)
    run(("git", "checkout", "--", "catalogs", "docs/INGESTION_CONTRACT.md"), workspace)
    run(("git", "clean", "-fd", "--", "catalogs"), workspace)
    run(("git", "checkout", original), workspace)
    run(("git", "branch", "-D", branch), workspace)


def checkout_branch(run: CommandRunner, workspace: Path, branch: str) -> None:
    """Switch back to ``branch``."""
    run(("git", "checkout", branch), workspace)


def branch_name(clock: Callable[[], datetime] | None) -> str:
    """Return ``ingest/hopper-YYYYMMDD-HHMMSS`` from ``clock`` or the current UTC time."""
    moment = clock() if clock is not None else datetime.now(UTC)
    return moment.strftime("ingest/hopper-%Y%m%d-%H%M%S")


def _pr_argv(
    branch: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    written_by_title: Mapping[str, str] | None = None,
    participants: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Build the ``gh pr create`` command for markprovenzano/mprovenAI."""
    body = summarize_rows(rows, written_by_title=written_by_title, participants=participants)
    return (
        "gh",
        "pr",
        "create",
        "--repo",
        REPO,
        "--base",
        "main",
        "--head",
        branch,
        "--title",
        "feat: ingest planned hopper ideas",
        "--body",
        body,
    )


def _pr_url(output: str) -> str:
    """Return the first URL printed by ``gh pr create``."""
    return next((ln.strip() for ln in output.splitlines() if ln.strip().startswith("https://")), "")


def preflight_publish_git(run: CommandRunner, workspace: Path) -> str | None:
    """Return a hold message if git status is dirty/unreadable or gh is unavailable."""
    code, out, _err = run(("git", "status", "--porcelain"), workspace)
    if code != 0:
        return "Publish is waiting on a readable Git working tree."
    if out.strip():
        return (
            "Publish runs from a clean working tree so the hopper branch carries "
            "the staged catalog batch."
        )
    if not _ok(run(("gh", "--version"), workspace)):
        return (
            "Publish is waiting on the GitHub CLI. Install gh, sign in, "
            "and rerun triage with --publish."
        )
    return None


def _ok(result: tuple[int, str, str]) -> bool:
    """Return True when a command exits 0."""
    return result[0] == 0
