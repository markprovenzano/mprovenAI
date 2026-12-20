"""Git and GitHub commands for a fail-closed hopper publish."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.ingest_parts.pipeline import ingest_candidate_batch
from mprovenAI.harness.runtime_policy import redact_sensitive_text

REPO = "markprovenzano/mprovenAI"
CommandRunner = Callable[[Sequence[str], Path], tuple[int, str, str]]
_GATE_HIT_RE = re.compile(r"^(?:HIT|FAIL|FAILURE_CONTEXT|ERROR)\s+([A-Za-z0-9_.-]+)")
_MAX_GATE_ERROR_LINES = 12
_BUCKET_LABELS = {
    "mprovenai_catalog": "Added",
    "mprovenai_roadmap": "Roadmap",
    "external_ideas": "External",
    "skip": "Already recorded",
}


def summarize_rows(rows: Sequence[Mapping[str, Any]]) -> str:
    """Render a plain-English added-versus-recorded pull request body."""
    lines = ["## Summary", "", "Checker-approved planned entries are ready for review.", ""]
    for row in rows:
        label = _BUCKET_LABELS.get(str(row.get("bucket") or ""), "Recorded")
        lines.append(f"- {label}: {row.get('title') or 'idea'}")
    return "\n".join(lines) + "\n"


def run_command(argv: Sequence[str], cwd: Path) -> tuple[int, str, str]:
    """Run one git or gh command with prompts disabled."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GH_PROMPT_DISABLED"] = "1"
    proc = subprocess.run(
        list(argv),
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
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


def default_gates(workspace: Path) -> tuple[int, str]:
    """Run ``python -m mprovenAI.harness.run_gates`` in ``workspace``."""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    src = os.pathsep.join(["src", env.get("PYTHONPATH", "")]).strip(os.pathsep)
    env["PYTHONPATH"] = src
    proc = subprocess.run(
        [sys.executable, "-m", "mprovenAI.harness.run_gates"],
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    output = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    non_pass = [line for line in output.splitlines() if not line.strip().startswith("PASS ")]
    condensed = "\n".join(non_pass).strip()
    return proc.returncode, (condensed or output)[-6000:]


def commit_push_pr(
    run: CommandRunner,
    workspace: Path,
    branch: str,
    rows: Sequence[Mapping[str, Any]],
) -> tuple[str, bool]:
    """Commit the catalog update, push it, and open the pull request."""
    message = (
        "feat: ingest planned hopper ideas\n\n"
        "Stage checker-approved planned catalog entries from idea triage.\n"
    )
    if not _ok(run(("git", "add", "--", "catalogs", "docs/INGESTION_CONTRACT.md"), workspace)):
        return "", False
    if not _ok(run(("git", "commit", "-m", message), workspace)):
        return "", False
    if not _ok(run(("git", "push", "-u", "origin", "HEAD"), workspace)):
        return "", False
    code, out, _err = run(_pr_argv(branch, rows), workspace)
    if code != 0:
        return "", True
    return _pr_url(out), True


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


def _pr_argv(branch: str, rows: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    """Build the ``gh pr create`` command for markprovenzano/mprovenAI."""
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
        summarize_rows(rows),
    )


def _pr_url(output: str) -> str:
    """Return the first URL printed by ``gh pr create``."""
    for line in output.splitlines():
        cleaned = line.strip()
        if cleaned.startswith("https://"):
            return cleaned
    return ""


def _ok(result: tuple[int, str, str]) -> bool:
    """Return True when a command exits 0."""
    return result[0] == 0
