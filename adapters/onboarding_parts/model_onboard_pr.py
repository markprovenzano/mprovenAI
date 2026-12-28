"""Atomic snapshot rollback and PR handoff helpers for warehouse model graduation."""

from __future__ import annotations

import io
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.ingest_parts.companions import _atomic_write_compact_json
from adapters.ingest_parts.contract_export import (
    CONTRACT_RELATIVE_PATH,
    write_ingestion_contract,
)
from adapters.promote_parts.pr_boundary import (
    DEFAULT_REPO,
    CommandRunner,
    _default_run_command,
    _pr_url_from_output,
    validate_feature_branch_name,
)
from mprovenAI.harness.run_gates import run_gates_from_catalog

from .model_onboard_shards import rel_posix

GatesRunner = Callable[[Path], list[str]]


def snapshot_files(paths: Sequence[Path]) -> list[tuple[Path, bytes | None]]:
    """Capture pre-write bytes (or None for absent files) for deterministic rollback."""
    return [(path, path.read_bytes() if path.is_file() else None) for path in paths]


def restore_snapshot(snapshot: Sequence[tuple[Path, bytes | None]]) -> None:
    """Restore pre-write bytes and remove newly created files after a gate failure."""
    for path, content in snapshot:
        if content is None:
            if path.is_file():
                path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)


def render_warehouse_pr_body(candidates: Sequence[Mapping[str, Any]]) -> str:
    """Render a compact markdown summary table for human-reviewed PR creation."""
    lines = [
        "## Warehouse-Verified Model Self-Graduation",
        "",
        "Human review and merge approval are required ahead of merging into `main`.",
        "",
        "| Slot ID | Provider | Upstream Model | Samples | Pass Rate | Target Shard |",
        "| :--- | :--- | :--- | ---: | ---: | :--- |",
    ]
    for row in candidates:
        lines.append(
            f"| `{row['slot_id']}` | `{row['provider']}` | `{row['upstream_model']}` | "
            f"{row['sample_count']} | {float(row['pass_rate']):.1%} | `{row['target_shard']}` |"
        )
    return "\n".join(lines) + "\n"


def _held_pr(branch: str, summary: str) -> dict[str, Any]:
    return {
        "status": "held",
        "branch_name": branch,
        "pr_url": "",
        "approval_required": True,
        "summary": summary,
    }


def _create_pr_with_body_file(  # noqa: PLR0913
    run: CommandRunner,
    workspace: Path,
    *,
    repo: str,
    base_branch: str,
    feature_branch: str,
    title: str,
    body_text: str,
) -> tuple[int, str]:
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".md", prefix="mproven_onboard_pr_", encoding="utf-8", delete=False
    ) as tmp_body:
        tmp_body.write(body_text)
        body_file = Path(tmp_body.name)
    try:
        pr_code, pr_out, _pr_err = run(
            (
                "gh",
                "pr",
                "create",
                "--repo",
                repo,
                "--base",
                base_branch,
                "--head",
                feature_branch,
                "--title",
                title,
                "--body-file",
                str(body_file),
            ),
            workspace,
        )
    finally:
        if body_file.is_file():
            body_file.unlink()
    return pr_code, pr_out


def _stage_commit_push(
    run: CommandRunner,
    workspace: Path,
    *,
    written_files: Sequence[str],
    feature_branch: str,
    title: str,
) -> bool:
    for argv in (
        ("git", "add", "--", *written_files),
        ("git", "commit", "-m", title),
        ("git", "push", "-u", "origin", feature_branch),
    ):
        if run(argv, workspace)[0] != 0:
            return False
    return True


def _resolve_feature_branch(branch_name: str | None, clock: Callable[[], datetime] | None) -> str:
    if branch_name and branch_name.strip():
        return branch_name.strip()
    moment = clock() if clock is not None else datetime.now(UTC)
    return f"feat/onboard-warehouse-models-{moment.strftime('%Y%m%d-%H%M%S')}"


def _read_current_branch(run: CommandRunner, workspace: Path) -> str | None:
    code, head_out, _err = run(("git", "rev-parse", "--abbrev-ref", "HEAD"), workspace)
    branch = head_out.strip()
    return branch if code == 0 and branch and branch != "HEAD" else None


def open_warehouse_graduation_pr(  # noqa: PLR0913
    workspace: Path,
    *,
    written_files: Sequence[str],
    candidates: Sequence[Mapping[str, Any]],
    run_command: CommandRunner | None = None,
    repo: str = DEFAULT_REPO,
    base_branch: str = "main",
    branch_name: str | None = None,
    clock: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Create a feature branch, commit verified writes, push, and open a human-reviewed PR."""
    run = run_command or _default_run_command
    feature_branch = _resolve_feature_branch(branch_name, clock)
    if branch_err := validate_feature_branch_name(feature_branch):
        return _held_pr(feature_branch, branch_err)
    original_branch = _read_current_branch(run, workspace)
    if original_branch is None:
        return _held_pr(feature_branch, "Waiting on a readable named Git HEAD ahead of PR open.")
    created_branch = original_branch != feature_branch
    if created_branch and run(("git", "checkout", "-b", feature_branch), workspace)[0] != 0:
        return _held_pr(feature_branch, f"Unable to create feature branch {feature_branch}.")
    title = f"feat: onboard {len(candidates)} warehouse-verified model slot(s)"
    if not _stage_commit_push(
        run, workspace, written_files=written_files, feature_branch=feature_branch, title=title
    ):
        if created_branch:
            run(("git", "checkout", original_branch), workspace)
        return _held_pr(feature_branch, f"Staging, commit, or push held on {feature_branch}.")
    pr_code, pr_out = _create_pr_with_body_file(
        run,
        workspace,
        repo=repo,
        base_branch=base_branch,
        feature_branch=feature_branch,
        title=title,
        body_text=render_warehouse_pr_body(candidates),
    )
    if created_branch:
        run(("git", "checkout", original_branch), workspace)
    pr_url = _pr_url_from_output(pr_out) if pr_code == 0 else ""
    if not pr_url:
        return _held_pr(feature_branch, f"Branch {feature_branch} pushed; awaiting GitHub PR.")
    return {
        "status": "opened",
        "branch_name": feature_branch,
        "pr_url": pr_url,
        "approval_required": True,
        "summary": f"Opened human-reviewed PR {pr_url} from {feature_branch}.",
    }


def _nonempty_lines(text: str) -> list[str]:
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


def _emit_gate_runner_output(exit_code: int, out_text: str, err_text: str) -> list[str]:
    out_lines = _nonempty_lines(out_text)
    if exit_code == 0:
        passed = sum(1 for ln in out_lines if ln.startswith("PASS "))
        print(f"Deterministic gates: {passed} passed (0 hits)")
        return []
    combined = (*out_lines, *_nonempty_lines(err_text))
    hits = [ln for ln in combined if ln.startswith("HIT ") or not ln.startswith("PASS ")]
    hits = hits or [f"run_gates exited with status {exit_code}"]
    print("\n".join(hits))
    return hits


def _default_gates_runner(workspace: Path) -> list[str]:
    out_buf, err_buf = io.StringIO(), io.StringIO()
    with redirect_stdout(out_buf), redirect_stderr(err_buf):
        exit_code = run_gates_from_catalog(
            gates_path=workspace / "catalogs" / "gates.json",
            failures_path=workspace / "catalogs" / "failures.json",
            base_dir=workspace,
        )
    return _emit_gate_runner_output(exit_code, out_buf.getvalue(), err_buf.getvalue())


def refresh_ingestion_contract_if_present(ws: Path) -> str | None:
    """Regenerate ``docs/INGESTION_CONTRACT.md`` when present, returning its path if changed."""
    contract_path = ws / CONTRACT_RELATIVE_PATH
    if not contract_path.is_file():
        return None
    before_bytes = contract_path.read_bytes()
    write_ingestion_contract(ws)
    after_bytes = contract_path.read_bytes()
    return CONTRACT_RELATIVE_PATH.as_posix() if after_bytes != before_bytes else None


def apply_and_maybe_open_pr(  # noqa: PLR0913
    ws: Path,
    staged_docs: Mapping[Path, dict[str, Any]],
    preview_rows: Sequence[Mapping[str, Any]],
    *,
    open_pr: bool,
    gates_runner: GatesRunner | None,
    run_command: CommandRunner | None,
    repo: str,
    base_branch: str,
    branch_name: str | None,
    clock: Callable[[], datetime] | None,
) -> tuple[list[str], bool, list[str], dict[str, Any] | None]:
    """Write staged docs atomically, verify deterministic gates, roll back on hit, or open PR."""
    contract_path = ws / CONTRACT_RELATIVE_PATH
    snapshot_paths = list(staged_docs.keys())
    if contract_path.is_file():
        snapshot_paths.append(contract_path)
    snapshot = snapshot_files(snapshot_paths)
    written: list[str] = []
    for path, doc in staged_docs.items():
        _atomic_write_compact_json(path, doc)
        written.append(rel_posix(path, ws))
    if refreshed := refresh_ingestion_contract_if_present(ws):
        written.append(refreshed)
    if not open_pr:
        return written, False, [], None
    gate_hits = list((gates_runner or _default_gates_runner)(ws))
    if gate_hits:
        restore_snapshot(snapshot)
        return [], True, gate_hits, None
    pr_result = open_warehouse_graduation_pr(
        ws,
        written_files=written,
        candidates=preview_rows,
        run_command=run_command,
        repo=repo,
        base_branch=base_branch,
        branch_name=branch_name,
        clock=clock,
    )
    return written, False, [], pr_result


__all__ = [
    "GatesRunner",
    "apply_and_maybe_open_pr",
    "open_warehouse_graduation_pr",
    "refresh_ingestion_contract_if_present",
    "render_warehouse_pr_body",
    "restore_snapshot",
    "snapshot_files",
]
