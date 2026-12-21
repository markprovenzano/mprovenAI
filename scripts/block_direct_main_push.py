"""Local Git pre-push hook blocking direct pushes to ``main`` or ``master``.

Provides free branch protection on private repositories by enforcing the
promote-via-PR boundary: automated and local loops push feature branches and
open pull requests for human merge approval.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping, Sequence

PROTECTED_BRANCHES: frozenset[str] = frozenset({"main", "master"})
PROTECTED_REFS: frozenset[str] = frozenset(f"refs/heads/{b}" for b in PROTECTED_BRANCHES)
_MIN_REF_PARTS = 3
_GIT_HOOK_ARG_COUNT = 2


def _normalize_ref_branch(ref: str) -> str:
    cleaned = str(ref or "").strip()
    if cleaned.startswith("refs/heads/"):
        return cleaned[len("refs/heads/") :]
    return cleaned


def find_protected_push_targets(
    *,
    env: Mapping[str, str] | None = None,
    stdin_lines: Sequence[str] | None = None,
    current_branch: str | None = None,
) -> list[str]:
    """Return any protected branch names targeted by the pending push."""
    source_env = os.environ if env is None else env
    blocked: list[str] = []

    for env_key in ("PRE_COMMIT_TO_REF", "PRE_COMMIT_REMOTE_BRANCH", "PRE_COMMIT_LOCAL_BRANCH"):
        raw = str(source_env.get(env_key) or "").strip()
        branch = _normalize_ref_branch(raw)
        if branch in PROTECTED_BRANCHES and branch not in blocked:
            blocked.append(branch)

    for line in stdin_lines or ():
        parts = line.strip().split()
        if len(parts) >= _MIN_REF_PARTS:
            for candidate_ref in (parts[0], parts[2]):
                branch = _normalize_ref_branch(candidate_ref)
                if (
                    candidate_ref in PROTECTED_REFS or branch in PROTECTED_BRANCHES
                ) and branch not in blocked:
                    blocked.append(branch)

    if not blocked and current_branch:
        branch = _normalize_ref_branch(current_branch)
        if branch in PROTECTED_BRANCHES:
            blocked.append(branch)
    return blocked


def _detect_current_branch() -> str:
    proc = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def main(
    *,
    env: Mapping[str, str] | None = None,
    stdin_lines: Sequence[str] | None = None,
    current_branch: str | None = None,
    argv: Sequence[str] | None = None,
) -> int:
    """Exit 1 when a push targets ``main`` or ``master``, else exit 0."""
    source_env = os.environ if env is None else env
    args = sys.argv[1:] if argv is None else list(argv)
    lines = list(stdin_lines) if stdin_lines is not None else []
    has_pre_commit_ref = any(
        str(source_env.get(k) or "").strip()
        for k in ("PRE_COMMIT_TO_REF", "PRE_COMMIT_REMOTE_BRANCH", "PRE_COMMIT_LOCAL_BRANCH")
    )
    should_read_stdin = (
        stdin_lines is None
        and not has_pre_commit_ref
        and ("--read-stdin" in args or len(args) >= _GIT_HOOK_ARG_COUNT)
        and not sys.stdin.isatty()
    )
    if should_read_stdin:
        lines = sys.stdin.read().splitlines()
    branch = current_branch if current_branch is not None else _detect_current_branch()
    blocked = find_protected_push_targets(env=source_env, stdin_lines=lines, current_branch=branch)
    if blocked:
        names = ", ".join(blocked)
        print(
            f"BLOCKED: Direct push to protected branch ({names}) is held by the local "
            "promote-via-PR boundary. Push a dedicated feature branch and open a pull "
            "request against main for human merge approval.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
