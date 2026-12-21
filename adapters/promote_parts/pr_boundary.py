"""PR-only promotion boundary keeping ``main`` protected behind human merge approval."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.model_check_parts.reviewer_routing import format_participants_markdown
from mprovenAI.harness.runtime_policy import redact_payload_values

from .scorecard_diff import render_scorecard_pr_body

PROTECTED_BRANCHES: frozenset[str] = frozenset({"main", "master"})
DEFAULT_REPO = "markprovenzano/mprovenAI"
CommandRunner = Callable[[Sequence[str], Path], tuple[int, str, str]]
VerifyRunner = Callable[[Path], tuple[int, str]]


@dataclass(frozen=True)
class PromotionRequest:
    """Inputs for one PR-only promotion cycle keeping ``main`` strictly protected."""

    workspace_root: Path = Path(".")
    branch_prefix: str = "promote/eval"
    branch_name: str | None = None
    base_branch: str = "main"
    repo: str = DEFAULT_REPO
    title: str = "chore: propose verified improvement via pull request"
    body: str = ""
    staged_paths: tuple[str, ...] = ()
    scorecard_diff: Mapping[str, Any] | None = None
    participants: Mapping[str, Any] | None = None
    dry_run: bool = True
    run_command: CommandRunner | None = None
    verify_runner: VerifyRunner | None = None
    clock: Callable[[], datetime] | None = None


def validate_feature_branch_name(branch: str) -> str | None:
    """Return an error message when ``branch`` targets a protected branch or detached HEAD."""
    cleaned = str(branch or "").strip()
    if not cleaned or cleaned == "HEAD":
        return "Feature branch name must be a non-empty named Git branch."
    normalized = cleaned.removeprefix("refs/heads/")
    if normalized in PROTECTED_BRANCHES:
        return (
            f"Direct mutation or push to protected branch {normalized!r} is blocked; "
            "use a dedicated feature branch and open a pull request."
        )
    return None


def _default_run_command(argv: Sequence[str], cwd: Path) -> tuple[int, str, str]:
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


def _default_quiet_verify(workspace: Path) -> tuple[int, str]:
    """Run ``scripts/quiet_checks.py`` so automated PRs pass quiet verification ahead of push."""
    script = workspace / "scripts" / "quiet_checks.py"
    if not script.is_file():
        return 0, "quiet_checks script absent in external workspace"
    proc = subprocess.run(
        [sys.executable, str(script)],
        cwd=workspace,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    output = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
    return proc.returncode, output[-4000:]


def _resolve_feature_branch(request: PromotionRequest) -> str:
    if request.branch_name and request.branch_name.strip():
        return request.branch_name.strip()
    moment = request.clock() if request.clock is not None else datetime.now(UTC)
    prefix = request.branch_prefix.strip().rstrip("/") or "promote/eval"
    return f"{prefix}-{moment.strftime('%Y%m%d-%H%M%S')}"


def _build_pr_body(request: PromotionRequest) -> str:
    parts: list[str] = []
    if request.body.strip():
        parts.append(request.body.strip())
    if isinstance(request.scorecard_diff, Mapping):
        parts.append(
            render_scorecard_pr_body(
                request.scorecard_diff,
                participants=request.participants,
            ).strip()
        )
    elif isinstance(request.participants, Mapping):
        panel_lines = format_participants_markdown(request.participants)
        if panel_lines:
            parts.append("\n".join(panel_lines).strip())
        parts.append("Human merge approval is required ahead of merging into `main`.")
    else:
        parts.append("Human merge approval is required ahead of merging into `main`.")
    return "\n\n".join(parts) + "\n"


def _pr_url_from_output(output: str) -> str:
    for line in output.splitlines():
        cleaned = line.strip()
        if cleaned.startswith("https://"):
            return cleaned
    return ""


def _held_report(
    summary: str,
    *,
    branch: str,
    pr_body: str = "",
    scorecard_diff: Mapping[str, Any] | None = None,
    verification_output: str = "",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": "held",
        "branch_name": branch,
        "pr_url": "",
        "pr_body": pr_body,
        "approval_required": True,
        "direct_main_push_blocked": True,
        "catalogs_mutated": False,
        "summary": summary,
    }
    if scorecard_diff is not None:
        payload["scorecard_diff"] = dict(scorecard_diff)
    if verification_output:
        payload["verification_output"] = verification_output
    return dict(redact_payload_values(payload, redact_pii=True))


def _preview_report(request: PromotionRequest, feature_branch: str, pr_body: str) -> dict[str, Any]:
    return dict(
        redact_payload_values(
            {
                "status": "preview_ready",
                "branch_name": feature_branch,
                "base_branch": request.base_branch,
                "pr_title": request.title,
                "pr_body": pr_body,
                "pr_url": "",
                "approval_required": True,
                "direct_main_push_blocked": True,
                "catalogs_mutated": False,
                "summary": (
                    f"Prepared PR-only promotion preview for branch {feature_branch}; "
                    "main remains untouched until human merge approval."
                ),
            },
            redact_pii=True,
        )
    )


def _commit_and_push_feature(
    request: PromotionRequest,
    run: CommandRunner,
    workspace: Path,
    feature_branch: str,
    original_branch: str,
) -> tuple[bool, str, bool]:
    """Create feature branch if needed, stage, commit, and push exclusively to feature branch."""
    created_branch = original_branch != feature_branch
    if created_branch and run(("git", "checkout", "-b", feature_branch), workspace)[0] != 0:
        return False, f"Unable to create isolated feature branch {feature_branch}.", False
    add_argv = (
        ("git", "add", "--", *request.staged_paths)
        if request.staged_paths
        else ("git", "add", "-u")
    )
    if (
        run(add_argv, workspace)[0] != 0
        or run(("git", "commit", "-m", request.title), workspace)[0] != 0
    ):
        if created_branch:
            run(("git", "checkout", original_branch), workspace)
            run(("git", "branch", "-D", feature_branch), workspace)
        return (
            False,
            "Promotion held because staging or committing on the feature branch failed.",
            False,
        )
    if run(("git", "push", "-u", "origin", feature_branch), workspace)[0] != 0:
        if created_branch:
            run(("git", "checkout", original_branch), workspace)
        return (
            False,
            f"Promotion held because pushing feature branch {feature_branch} failed.",
            False,
        )
    return True, "", created_branch


def _execute_branch_pr_flow(
    request: PromotionRequest, feature_branch: str, pr_body: str
) -> dict[str, Any]:
    """Run quiet verification, push feature branch, and open PR for human merge approval."""
    workspace = Path(request.workspace_root)
    run = request.run_command or _default_run_command
    verify = request.verify_runner or _default_quiet_verify
    v_code, v_out = verify(workspace)
    if v_code != 0:
        return _held_report(
            "Promotion held because quiet verification reported failing checks.",
            branch=feature_branch,
            pr_body=pr_body,
            scorecard_diff=request.scorecard_diff,
            verification_output=v_out,
        )
    code, head_out, _err = run(("git", "rev-parse", "--abbrev-ref", "HEAD"), workspace)
    original_branch = head_out.strip()
    if code != 0 or not original_branch or original_branch == "HEAD":
        return _held_report(
            "Promotion is waiting on a readable named Git HEAD.",
            branch=feature_branch,
            pr_body=pr_body,
        )
    ok, err_msg, created_branch = _commit_and_push_feature(
        request, run, workspace, feature_branch, original_branch
    )
    if not ok:
        return _held_report(err_msg, branch=feature_branch, pr_body=pr_body)
    pr_code, pr_out, _pr_err = run(
        (
            "gh",
            "pr",
            "create",
            "--repo",
            request.repo,
            "--base",
            request.base_branch,
            "--head",
            feature_branch,
            "--title",
            request.title,
            "--body",
            pr_body,
        ),
        workspace,
    )
    if created_branch:
        run(("git", "checkout", original_branch), workspace)
    pr_url = _pr_url_from_output(pr_out) if pr_code == 0 else ""
    if not pr_url:
        return _held_report(
            f"Feature branch {feature_branch} pushed; awaiting GitHub pull request creation.",
            branch=feature_branch,
            pr_body=pr_body,
        )
    return dict(
        redact_payload_values(
            {
                "status": "opened",
                "branch_name": feature_branch,
                "base_branch": request.base_branch,
                "pr_title": request.title,
                "pr_body": pr_body,
                "pr_url": pr_url,
                "approval_required": True,
                "direct_main_push_blocked": True,
                "catalogs_mutated": False,
                "summary": f"Opened pull request {pr_url} from {feature_branch} for human merge.",
            },
            redact_pii=True,
        )
    )


def promote_via_pr_boundary(request: PromotionRequest) -> dict[str, Any]:
    """Enforce feature-branch isolation, quiet verification, and PR-only human merge approval."""
    feature_branch = _resolve_feature_branch(request)
    pr_body = _build_pr_body(request)
    if branch_err := validate_feature_branch_name(feature_branch):
        return _held_report(branch_err, branch=feature_branch, pr_body=pr_body)
    diff = request.scorecard_diff
    if isinstance(diff, Mapping) and (
        diff.get("status") == "regressed_hold" or bool(diff.get("regressions"))
    ):
        return _held_report(
            "Promotion held because candidate scorecard regressed below the saved baseline.",
            branch=feature_branch,
            pr_body=pr_body,
            scorecard_diff=diff,
        )
    if request.dry_run:
        return _preview_report(request, feature_branch, pr_body)
    return _execute_branch_pr_flow(request, feature_branch, pr_body)


def promote_dogfood_result_via_pr(  # noqa: PLR0913
    result: Mapping[str, Any],
    *,
    workspace_root: Path | str,
    task_prompt: str,
    dry_run: bool = True,
    run_command: CommandRunner | None = None,
    verify_runner: VerifyRunner | None = None,
) -> dict[str, Any]:
    """Promote one verified dogfood result exclusively on a feature branch via pull request."""
    changed = tuple(str(p) for p in (result.get("changed_files") or ()) if str(p).strip())
    body = (
        f"## Automated Dogfood Slice\n\n"
        f"- Task: {task_prompt.strip()}\n"
        f"- Changed files: {', '.join(changed) or 'none'}\n"
    )
    participants = result.get("participants")
    return promote_via_pr_boundary(
        PromotionRequest(
            workspace_root=Path(workspace_root),
            branch_prefix="dogfood/slice",
            title=f"feat: {task_prompt.strip()[:64]}",
            body=body,
            staged_paths=changed,
            participants=participants if isinstance(participants, Mapping) else None,
            dry_run=dry_run,
            run_command=run_command,
            verify_runner=verify_runner,
        )
    )


__all__ = [
    "DEFAULT_REPO",
    "PROTECTED_BRANCHES",
    "PromotionRequest",
    "promote_dogfood_result_via_pr",
    "promote_via_pr_boundary",
    "validate_feature_branch_name",
]
