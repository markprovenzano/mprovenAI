"""Bounded parallel unittest shards, timeout guards, coverage combine, and quiet execution."""

from __future__ import annotations

import inspect
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

DEFAULT_SHARD_TIMEOUT_SECONDS = 300  # safety-invariant: prevent hung Windows test shard worker
SHARD_TIMEOUT_EXIT_CODE = 124  # safety-invariant: standard POSIX timeout exit code
_RAN_COUNT_RE = re.compile(r"Ran\s+(\d+)\s+tests?\s+in\s+[0-9.]+s")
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


def default_worker_count(cpu_count: int | None = None) -> int:
    """Return the default parallel worker count: ``min(4, cpu_count or 2)``."""
    detected = os.cpu_count() if cpu_count is None else cpu_count
    return min(4, detected or 2)


def discover_test_modules(repo_root: Path) -> list[str]:
    """Return sorted ``tests/test_*.py`` module paths relative to ``repo_root``."""
    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        return []
    found = (path for path in tests_dir.glob("test_*.py") if path.is_file())
    return sorted(path.relative_to(repo_root).as_posix() for path in found)


def partition_test_modules(modules: Sequence[str], workers: int) -> list[list[str]]:
    """Round-robin partition test modules across a bounded worker count."""
    clean = [str(item).strip() for item in modules if str(item).strip()]
    if not clean:
        return []
    width = max(1, min(int(workers), len(clean)))
    shards: list[list[str]] = [[] for _ in range(width)]
    for index, module in enumerate(clean):
        shards[index % width].append(module)
    return [shard for shard in shards if shard]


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
    return subprocess.run(
        list(argv),
        cwd=str(cwd),
        env=dict(env),
        shell=False,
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


def _coverage_env(base_env: Mapping[str, str], coverage_file: Path) -> dict[str, str]:
    env = dict(base_env)
    env["COVERAGE_FILE"] = str(coverage_file)
    return env


def _runner_accepts_timeout(runner: Callable[..., Any]) -> bool:
    try:
        params = inspect.signature(runner).parameters
    except (TypeError, ValueError):
        return False
    return "timeout" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _as_text(raw: Any) -> str:
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw) if raw else ""


@dataclass(frozen=True)
class _ShardResult:
    index: int
    cov_path: Path
    modules: tuple[str, ...]
    elapsed: float
    timed_out: bool
    proc: subprocess.CompletedProcess[str]


def _run_one_shard(
    job: tuple[int, Sequence[str]],
    ctx: Mapping[str, Any],
) -> _ShardResult:
    index, shard = job
    mods = tuple(shard)
    total = int(ctx["total_shards"])
    timeout_s = float(ctx["shard_timeout"])
    cov_path = Path(str(ctx["tmp_dir"])) / f".coverage.worker{index}"
    argv = (str(ctx["python_exe"]), "-m", "coverage", "run", "-m", "unittest", "-q", *mods)
    runner = ctx["runner"]
    started = time.monotonic()
    try:
        if _runner_accepts_timeout(runner):
            proc = runner(
                argv,
                Path(str(ctx["repo_root"])),
                _coverage_env(ctx["env"], cov_path),
                timeout=timeout_s,
            )
        else:
            proc = runner(argv, Path(str(ctx["repo_root"])), _coverage_env(ctx["env"], cov_path))
    except subprocess.TimeoutExpired as exc:
        elapsed = round(time.monotonic() - started, 2)
        header = (
            f"TIMEOUT shard {index + 1}/{total} after {timeout_s:.0f}s; modules: {', '.join(mods)}"
        )
        stderr = "\n".join(part for part in (header, _as_text(exc.stderr).strip()) if part)
        proc = subprocess.CompletedProcess(
            list(argv), SHARD_TIMEOUT_EXIT_CODE, _as_text(exc.stdout), stderr
        )
        return _ShardResult(index, cov_path, mods, elapsed, True, proc)
    return _ShardResult(index, cov_path, mods, round(time.monotonic() - started, 2), False, proc)


def _format_shard_progress(result: _ShardResult, total: int) -> str:
    label = f"[shard {result.index + 1}/{total}]"
    if result.timed_out:
        return f"{label} TIMEOUT ({result.elapsed:.2f}s) -- {', '.join(result.modules)}"
    if result.proc.returncode == 0:
        match = _RAN_COUNT_RE.search(f"{result.proc.stdout}\n{result.proc.stderr}")
        detail = f"{match.group(1)} tests" if match else f"{len(result.modules)} modules"
        return f"{label} PASS ({result.elapsed:.2f}s) -- {detail}"
    return (
        f"{label} FAIL (exit {result.proc.returncode}, {result.elapsed:.2f}s) -- "
        f"{', '.join(result.modules)}"
    )


def run_parallel_coverage_tests(  # noqa: PLR0913
    *,
    python_exe: str,
    repo_root: Path,
    env: Mapping[str, str],
    fail_under: int,
    workers: int,
    runner: CommandRunner,
    modules: Sequence[str] | None = None,
    shard_timeout_seconds: float = DEFAULT_SHARD_TIMEOUT_SECONDS,
    emit_progress: bool = True,
    progress_stream: TextIO | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run bounded parallel unittest shards with timeouts, live progress, and coverage combine."""
    shard_modules = partition_test_modules(modules or discover_test_modules(repo_root), workers)
    if not shard_modules:
        return subprocess.CompletedProcess(
            [python_exe, "-m", "unittest"], 1, "", "tests/test_*.py modules missing"
        )
    started = time.monotonic()
    stdout_parts: list[str] = []
    stderr_parts: list[str] = []
    ran_total = 0
    stream = progress_stream or sys.stdout
    timeout_s = max(1.0, float(shard_timeout_seconds))
    with tempfile.TemporaryDirectory(prefix="mproven-cov-") as tmp:
        jobs = list(enumerate(shard_modules))
        shard_ctx: dict[str, Any] = {
            "python_exe": python_exe,
            "repo_root": repo_root,
            "env": env,
            "runner": runner,
            "tmp_dir": Path(tmp),
            "shard_timeout": timeout_s,
            "total_shards": len(jobs),
        }
        shard_results: list[_ShardResult] = []
        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            futures = [pool.submit(_run_one_shard, job, shard_ctx) for job in jobs]
            for fut in as_completed(futures):
                result = fut.result()
                shard_results.append(result)
                if emit_progress:
                    print(_format_shard_progress(result, len(jobs)), file=stream, flush=True)
        shard_results.sort(key=lambda item: item.index)
        coverage_files = [item.cov_path for item in shard_results]
        for item in shard_results:
            proc = item.proc
            stdout_parts.extend([proc.stdout] if proc.stdout else [])
            stderr_parts.extend([proc.stderr] if proc.stderr else [])
            if match := _RAN_COUNT_RE.search(f"{proc.stdout}\n{proc.stderr}"):
                ran_total += int(match.group(1))
            if proc.returncode != 0:
                combined = "\n".join(p for p in (*stdout_parts, *stderr_parts) if p.strip())
                args = list(proc.args) if proc.args else [python_exe]
                return subprocess.CompletedProcess(
                    args, int(proc.returncode), "\n".join(stdout_parts), combined
                )
        combine_env = {**dict(env), "COVERAGE_FILE": str(repo_root / ".coverage")}
        combine_proc = runner(
            (python_exe, "-m", "coverage", "combine", "--keep", *[str(p) for p in coverage_files]),
            repo_root,
            combine_env,
        )
        if combine_proc.returncode != 0:
            return combine_proc
        report_proc = runner(
            (python_exe, "-m", "coverage", "report", f"--fail-under={int(fail_under)}"),
            repo_root,
            combine_env,
        )
    elapsed = max(0.01, time.monotonic() - started)
    summary = f"Ran {ran_total} tests in {elapsed:.2f}s\n"
    stdout = "\n".join(p for p in (summary, report_proc.stdout, combine_proc.stdout) if p)
    stderr = "\n".join(p for p in (report_proc.stderr, combine_proc.stderr) if p)
    return subprocess.CompletedProcess(
        [python_exe, "-m", "coverage", "report"], int(report_proc.returncode), stdout, stderr
    )


def run_parallel_tests_check(  # noqa: PLR0913
    *,
    python_exe: str,
    cwd: Path,
    env: Mapping[str, str],
    fail_under: int,
    workers: int,
    runner: CommandRunner | None = None,
    scrub_env: Callable[[Mapping[str, str]], dict[str, str]] | None = None,
    shard_timeout_seconds: float = DEFAULT_SHARD_TIMEOUT_SECONDS,
    emit_progress: bool = True,
) -> CheckOutcome:
    """Run bounded parallel coverage shards with live override variables scrubbed."""
    exec_fn = runner or default_runner
    started = time.monotonic()
    effective = scrub_env(env) if scrub_env else dict(env)
    proc = run_parallel_coverage_tests(
        python_exe=python_exe,
        repo_root=cwd,
        env=effective,
        fail_under=fail_under,
        workers=workers,
        runner=exec_fn,
        shard_timeout_seconds=shard_timeout_seconds,
        emit_progress=emit_progress,
    )
    elapsed = round(time.monotonic() - started, 2)
    if proc.returncode != 0:
        combined_fail = "\n".join(
            part.rstrip() for part in (proc.stdout, proc.stderr) if part and part.strip()
        )
        return CheckOutcome(
            "tests", False, int(proc.returncode), elapsed, f"exit {proc.returncode}", combined_fail
        )
    return CheckOutcome(
        "tests",
        True,
        0,
        elapsed,
        summarize_output_tail("tests", proc.stdout or "", proc.stderr or ""),
    )


def execute_check_specs(  # noqa: PLR0913
    specs: Sequence[CheckSpec],
    *,
    cwd: Path,
    env: Mapping[str, str],
    runner: CommandRunner | None,
    parallel: bool,
    python_exe: str,
    fail_under: int,
    workers: int,
    serial_tests: bool,
    scrub_env: Callable[[Mapping[str, str]], dict[str, str]],
    shard_timeout_seconds: float = DEFAULT_SHARD_TIMEOUT_SECONDS,
    emit_progress: bool = True,
) -> list[CheckOutcome]:
    """Run selected checks, using parallel coverage shards for the full tests check."""
    use_parallel_tests = (not serial_tests) and runner is None
    outcomes: list[CheckOutcome] = []
    pending: list[CheckSpec] = []

    def _flush() -> None:
        if not pending:
            return
        if parallel and runner is None and len(pending) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(pending))) as pool:
                futures = [
                    pool.submit(run_check, spec, cwd=cwd, env=env, runner=None, scrub_env=scrub_env)
                    for spec in pending
                ]
                outcomes.extend(fut.result() for fut in futures)
        else:
            outcomes.extend(
                run_check(spec, cwd=cwd, env=env, runner=runner, scrub_env=scrub_env)
                for spec in pending
            )
        pending.clear()

    for spec in specs:
        if spec.name == "tests" and use_parallel_tests:
            _flush()
            outcomes.append(
                run_parallel_tests_check(
                    python_exe=python_exe,
                    cwd=cwd,
                    env=env,
                    fail_under=fail_under,
                    workers=workers,
                    runner=None,
                    scrub_env=scrub_env,
                    shard_timeout_seconds=shard_timeout_seconds,
                    emit_progress=emit_progress,
                )
            )
            continue
        pending.append(spec)
    _flush()
    return outcomes
