"""Core data structures, subprocess execution, and formatting for quiet verification checks."""

from __future__ import annotations

import re
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

_RAN_TESTS_RE = re.compile(r"Ran\s+\d+\s+tests?\s+in\s+[0-9.]+s")
_TOTAL_COV_RE = re.compile(r"^TOTAL\s+.*?(\d+%)\s*$", re.MULTILINE)
CommandRunner = Callable[
    [Sequence[str], Path, Mapping[str, str]],
    subprocess.CompletedProcess[str],
]


@dataclass(frozen=True)
class CheckSpec:
    """Declarative verification step executed sequentially inside ``repo_root``."""

    name: str
    commands: tuple[tuple[str, ...], ...]
    scrub_live_env: bool = False


@dataclass(frozen=True)
class CheckOutcome:
    """Compact pass/fail result for one verification check."""

    name: str
    passed: bool
    returncode: int
    elapsed_seconds: float
    summary_tail: str
    failure_output: str = ""


def summarize_output_tail(name: str, stdout: str, stderr: str) -> str:
    """Extract a concise one-line affirmative summary from passing command output."""
    combined = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)
    if name == "gates":
        pass_count = sum(1 for line in combined.splitlines() if line.startswith("PASS "))
        return f"{pass_count} gates passed" if pass_count > 0 else "gates clean"
    if name == "tests":
        bits: list[str] = []
        if ran := _RAN_TESTS_RE.search(combined):
            bits.append(ran.group(0))
        if cov := _TOTAL_COV_RE.search(combined):
            bits.append(f"coverage {cov.group(1)}")
        return ", ".join(bits) if bits else "tests ok"
    lines = [line.strip() for line in combined.splitlines() if line.strip()]
    return lines[-1][:100] if lines else "clean"


def default_runner(
    argv: Sequence[str],
    cwd: Path,
    env: Mapping[str, str],
    *,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one subprocess command quietly with UTF-8 output capture."""
    return subprocess.run(
        list(argv),
        cwd=str(cwd),
        env=dict(env),
        shell=False,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=timeout,
    )


def run_check(
    spec: CheckSpec,
    *,
    cwd: Path,
    env: Mapping[str, str],
    runner: CommandRunner | None = None,
    scrub_env: Callable[[Mapping[str, str]], dict[str, str]] | None = None,
) -> CheckOutcome:
    """Run all commands in ``spec`` quietly, returning full diagnostics only on failure."""
    exec_fn = runner or default_runner
    effective_env = scrub_env(env) if spec.scrub_live_env and scrub_env else dict(env)
    started = time.monotonic()
    out_parts: list[str] = []
    err_parts: list[str] = []
    for argv in spec.commands:
        proc = exec_fn(argv, cwd, effective_env)
        if proc.stdout:
            out_parts.append(proc.stdout)
        if proc.stderr:
            err_parts.append(proc.stderr)
        if proc.returncode != 0:
            combined_fail = "\n".join(
                part.rstrip() for part in (*out_parts, *err_parts) if part.strip()
            )
            return CheckOutcome(
                spec.name,
                False,
                int(proc.returncode),
                round(time.monotonic() - started, 2),
                f"exit {proc.returncode}",
                combined_fail,
            )
    return CheckOutcome(
        spec.name,
        True,
        0,
        round(time.monotonic() - started, 2),
        summarize_output_tail(spec.name, "\n".join(out_parts), "\n".join(err_parts)),
    )


def format_report(outcomes: Sequence[CheckOutcome], *, total_elapsed: float) -> str:
    """Render compact pass lines and full failure tracebacks when any check fails."""
    lines: list[str] = []
    for item in outcomes:
        if item.passed:
            lines.append(f"PASS {item.name} ({item.elapsed_seconds:.2f}s) -- {item.summary_tail}")
        else:
            lines.append(f"FAIL {item.name} (exit {item.returncode}, {item.elapsed_seconds:.2f}s)")
            if item.failure_output:
                lines.append(item.failure_output)
    passed_count = sum(1 for item in outcomes if item.passed)
    lines.append(f"SUMMARY: {passed_count}/{len(outcomes)} checks passed ({total_elapsed:.2f}s)")
    return "\n".join(lines)


def resolve_git_common_repo_root(repo_root: Path) -> Path | None:
    """Resolve the parent repository root when ``repo_root`` is a linked Git worktree."""
    git_marker = repo_root / ".git"
    if not git_marker.is_file():
        return None
    try:
        raw = git_marker.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw.lower().startswith("gitdir:"):
        return None
    git_dir = Path(raw.split(":", 1)[1].strip())
    if not git_dir.is_absolute():
        git_dir = (repo_root / git_dir).resolve()
    commondir_file = git_dir / "commondir"
    if commondir_file.is_file():
        try:
            rel_common = commondir_file.read_text(encoding="utf-8").strip()
        except OSError:
            rel_common = ""
        if rel_common:
            return (git_dir / rel_common).resolve().parent
    if git_dir.parent.name == "worktrees" and git_dir.parent.parent.name == ".git":
        return git_dir.parent.parent.parent
    return None


__all__ = [
    "CheckOutcome",
    "CheckSpec",
    "CommandRunner",
    "default_runner",
    "format_report",
    "resolve_git_common_repo_root",
    "run_check",
    "summarize_output_tail",
]
