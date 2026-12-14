"""Stdlib workspace-confined subprocess execution with timeouts, bounds, and redaction."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.sandbox_parts.injection import scan_untrusted_output
from adapters.sandbox_parts.policy import (
    SandboxPolicy,
    build_scrubbed_env,
    validate_sandbox_command,
)
from mprovenAI.harness.runtime_policy import redact_payload_values


@dataclass(frozen=True)
class SandboxProcessResult:
    """Raw subprocess execution outcome returned by an injectable process runner."""

    returncode: int | None
    stdout_bytes: bytes
    stderr_bytes: bytes
    timed_out: bool


SandboxProcessRunner = Callable[
    [Sequence[str], Path, Mapping[str, str], float],
    SandboxProcessResult,
]


def _default_process_runner(
    argv: Sequence[str],
    cwd: Path,
    env: Mapping[str, str],
    timeout_seconds: float,
) -> SandboxProcessResult:
    """Execute ``argv`` strictly with ``shell=False``, hard timeout, and clean termination."""
    proc = subprocess.Popen(
        list(argv),
        cwd=str(cwd),
        env=dict(env),
        shell=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        stdout_bytes, stderr_bytes = proc.communicate(timeout=timeout_seconds)
        return SandboxProcessResult(
            returncode=int(proc.returncode),
            stdout_bytes=stdout_bytes or b"",
            stderr_bytes=stderr_bytes or b"",
            timed_out=False,
        )
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout_bytes, stderr_bytes = proc.communicate()
        return SandboxProcessResult(
            returncode=None,
            stdout_bytes=stdout_bytes or b"",
            stderr_bytes=stderr_bytes or b"",
            timed_out=True,
        )


def _decode_bounded(raw_bytes: bytes, max_bytes: int) -> tuple[str, bool]:
    """Cap ``raw_bytes`` to ``max_bytes`` and decode UTF-8 safely with replacement."""
    truncated = len(raw_bytes) > max_bytes
    sliced = raw_bytes[:max_bytes] if truncated else raw_bytes
    return sliced.decode("utf-8", errors="replace"), truncated


def _build_redacted_result(  # noqa: PLR0913
    *,
    status: str,
    returncode: int | None,
    stdout: str,
    stderr: str,
    timed_out: bool,
    truncated: bool,
    duration_ms: int,
    cwd: str,
    policy_violations: Sequence[str],
    scan_output: bool = True,
) -> dict[str, Any]:
    """Assemble and redact the canonical sandbox execution result payload."""
    payload: dict[str, Any] = {
        "status": status,
        "returncode": returncode,
        "stdout": stdout,
        "stderr": stderr,
        "timed_out": timed_out,
        "truncated": truncated,
        "duration_ms": duration_ms,
        "cwd": cwd,
        "policy_violations": list(policy_violations),
        "catalogs_mutated": False,
    }
    if scan_output:
        combined = "\n".join(part for part in (stdout, stderr) if part)
        payload["untrusted_output_scan"] = scan_untrusted_output(
            combined,
            source="sandbox_command_output",
        )
    return dict(redact_payload_values(payload, redact_pii=True))


def run_sandboxed_command(  # noqa: PLR0913
    argv: Sequence[str],
    policy: SandboxPolicy,
    *,
    cwd: str | Path | None = None,
    path_args: Sequence[str | Path] = (),
    timeout_seconds: float | None = None,
    source_env: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
    process_runner: SandboxProcessRunner | None = None,
    scan_output: bool = True,
) -> dict[str, Any]:
    """Validate and execute one workspace-confined command with scrubbed env and redaction."""
    validation = validate_sandbox_command(
        argv,
        policy,
        cwd=cwd,
        path_args=path_args,
        timeout_seconds=timeout_seconds,
    )
    if not validation.allowed or validation.resolved_cwd is None:
        return _build_redacted_result(
            status="blocked",
            returncode=None,
            stdout="",
            stderr="",
            timed_out=False,
            truncated=False,
            duration_ms=0,
            cwd=str(cwd if cwd is not None else policy.workspace_root),
            policy_violations=validation.violations,
            scan_output=scan_output,
        )

    scrubbed_env = build_scrubbed_env(policy, source_env=source_env, extra_env=extra_env)
    runner = _default_process_runner if process_runner is None else process_runner
    started = time.monotonic()
    try:
        proc_result = runner(
            validation.resolved_argv,
            validation.resolved_cwd,
            scrubbed_env,
            validation.effective_timeout_seconds,
        )
    except OSError as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return _build_redacted_result(
            status="error",
            returncode=None,
            stdout="",
            stderr=f"Sandboxed executable invocation failed ({type(exc).__name__})",
            timed_out=False,
            truncated=False,
            duration_ms=elapsed_ms,
            cwd=str(validation.resolved_cwd),
            policy_violations=(),
            scan_output=scan_output,
        )

    elapsed_ms = int((time.monotonic() - started) * 1000)
    stdout_text, out_trunc = _decode_bounded(proc_result.stdout_bytes, policy.max_output_bytes)
    stderr_text, err_trunc = _decode_bounded(proc_result.stderr_bytes, policy.max_output_bytes)
    if proc_result.timed_out:
        status = "timeout"
    elif proc_result.returncode == 0:
        status = "ok"
    else:
        status = "error"
    return _build_redacted_result(
        status=status,
        returncode=proc_result.returncode,
        stdout=stdout_text,
        stderr=stderr_text,
        timed_out=proc_result.timed_out,
        truncated=out_trunc or err_trunc,
        duration_ms=elapsed_ms,
        cwd=str(validation.resolved_cwd),
        policy_violations=(),
    )
