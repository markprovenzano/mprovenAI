"""Bounded parallel unittest shards, LPT balancing, timeout guards, and coverage combine."""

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
from pathlib import Path
from typing import Any, TextIO

from scripts.quiet_checks_core import (
    CheckOutcome,
    CheckSpec,
    CommandRunner,
    default_runner,
    format_report,
    run_check,
    summarize_output_tail,
)
from scripts.quiet_checks_timings import (
    DEFAULT_TEST_TIMINGS_PATH,
    ShardResult,
    build_failed_shards_process,
    build_shard_argv,
    collect_shard_timings,
    detect_coverage_core_args,
    format_shard_progress,
    load_test_timings,
    partition_test_modules_balanced,
    save_test_timings,
)

DEFAULT_SHARD_TIMEOUT_SECONDS = 300  # safety-invariant: prevent hung Windows test shard worker
SHARD_TIMEOUT_EXIT_CODE = 124  # safety-invariant: standard POSIX timeout exit code
_RAN_COUNT_RE = re.compile(r"Ran\s+(\d+)\s+tests?\s+in\s+[0-9.]+s")


def default_worker_count(cpu_count: int | None = None) -> int:
    """Return the default parallel worker count: ``min(4, cpu_count or 2)``."""
    detected = os.cpu_count() if cpu_count is None else cpu_count
    return min(4, detected or 2)


def discover_test_modules(repo_root: Path) -> list[str]:
    """Return sorted ``tests/test_*.py`` module paths relative to ``repo_root``."""
    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        return []
    return sorted(
        p.relative_to(repo_root).as_posix() for p in tests_dir.glob("test_*.py") if p.is_file()
    )


def partition_test_modules(
    modules: Sequence[str], workers: int, *, timings: Mapping[str, float] | None = None
) -> list[list[str]]:
    """Longest-job-first bin-pack test modules when timings exist, else round-robin."""
    return partition_test_modules_balanced(modules, workers, timings=timings)


def _runner_accepts_timeout(runner: Callable[..., Any]) -> bool:
    try:
        params = inspect.signature(runner).parameters
    except (TypeError, ValueError):
        return False
    return "timeout" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _as_text(raw: Any) -> str:
    return (
        raw.decode("utf-8", errors="replace")
        if isinstance(raw, bytes)
        else (str(raw) if raw else "")
    )


def _run_one_shard(job: tuple[int, Sequence[str]], ctx: Mapping[str, Any]) -> ShardResult:
    index, shard = job
    mods = tuple(shard)
    total, timeout_s = int(ctx["total_shards"]), float(ctx["shard_timeout"])
    cov_path = Path(str(ctx["tmp_dir"])) / f".coverage.worker{index}"
    argv, timings_file = build_shard_argv(index, mods, ctx)
    cov_env = {**dict(ctx["env"]), "COVERAGE_FILE": str(cov_path)}
    runner, started = ctx["runner"], time.monotonic()
    try:
        if _runner_accepts_timeout(runner):
            proc = runner(argv, Path(str(ctx["repo_root"])), cov_env, timeout=timeout_s)
        else:
            proc = runner(argv, Path(str(ctx["repo_root"])), cov_env)
    except subprocess.TimeoutExpired as exc:
        elapsed = round(time.monotonic() - started, 2)
        header = (
            f"TIMEOUT shard {index + 1}/{total} after {timeout_s:.0f}s; modules: {', '.join(mods)}"
        )
        stderr = "\n".join(part for part in (header, _as_text(exc.stderr).strip()) if part)
        proc = subprocess.CompletedProcess(
            list(argv), SHARD_TIMEOUT_EXIT_CODE, _as_text(exc.stdout), stderr
        )
        return ShardResult(index, cov_path, timings_file, mods, elapsed, True, proc)
    return ShardResult(
        index, cov_path, timings_file, mods, round(time.monotonic() - started, 2), False, proc
    )


def _execute_shards_pool(
    jobs: Sequence[tuple[int, Sequence[str]]],
    shard_ctx: Mapping[str, Any],
    *,
    emit_progress: bool,
    stream: TextIO,
) -> list[ShardResult]:
    results: list[ShardResult] = []
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = [pool.submit(_run_one_shard, job, shard_ctx) for job in jobs]
        for fut in as_completed(futures):
            result = fut.result()
            results.append(result)
            if emit_progress:
                print(format_shard_progress(result, len(jobs)), file=stream, flush=True)
    results.sort(key=lambda item: item.index)
    return results


def _combine_and_report_coverage(  # noqa: PLR0913
    shard_results: Sequence[ShardResult],
    *,
    python_exe: str,
    repo_root: Path,
    env: Mapping[str, str],
    fail_under: int,
    runner: CommandRunner,
    started: float,
) -> subprocess.CompletedProcess[str]:
    ran_total = sum(
        int(m.group(1))
        for item in shard_results
        if (m := _RAN_COUNT_RE.search(f"{item.proc.stdout}\n{item.proc.stderr}"))
    )
    combine_env = {**dict(env), "COVERAGE_FILE": str(repo_root / ".coverage")}
    cov_files = [str(item.cov_path) for item in shard_results]
    combine_proc = runner(
        (python_exe, "-m", "coverage", "combine", "--keep", *cov_files), repo_root, combine_env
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
    timings_path: Path | None = None,
    record_timings: bool | None = None,
    coverage_core_args: Sequence[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run bounded LPT-balanced parallel coverage shards with timeouts and quiet failure output."""
    eff_timings_path = timings_path or (repo_root / DEFAULT_TEST_TIMINGS_PATH)
    shard_modules = partition_test_modules(
        modules or discover_test_modules(repo_root),
        workers,
        timings=load_test_timings(eff_timings_path),
    )
    if not shard_modules:
        return subprocess.CompletedProcess(
            [python_exe, "-m", "unittest"], 1, "", "tests/test_*.py modules missing"
        )
    started, stream = time.monotonic(), progress_stream or sys.stdout
    is_live = runner is default_runner
    should_record = is_live if record_timings is None else bool(record_timings)
    core_args = (
        tuple(coverage_core_args)
        if coverage_core_args is not None
        else (detect_coverage_core_args(python_exe, repo_root, env) if is_live else ())
    )
    with tempfile.TemporaryDirectory(prefix="mproven-cov-") as tmp:
        jobs = list(enumerate(shard_modules))
        shard_ctx: dict[str, Any] = {
            "python_exe": python_exe,
            "repo_root": repo_root,
            "env": env,
            "runner": runner,
            "tmp_dir": Path(tmp),
            "shard_timeout": max(1.0, float(shard_timeout_seconds)),
            "total_shards": len(jobs),
            "record_module_timings": should_record,
            "coverage_core_args": core_args,
        }
        shard_results = _execute_shards_pool(
            jobs, shard_ctx, emit_progress=emit_progress, stream=stream
        )
        if should_record and (fresh := collect_shard_timings(shard_results)):
            save_test_timings(eff_timings_path, fresh)
        failed = [item for item in shard_results if item.timed_out or item.proc.returncode != 0]
        if failed:
            return build_failed_shards_process(failed, len(jobs), python_exe)
        return _combine_and_report_coverage(
            shard_results,
            python_exe=python_exe,
            repo_root=repo_root,
            env=env,
            fail_under=fail_under,
            runner=runner,
            started=started,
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


__all__ = [
    "DEFAULT_SHARD_TIMEOUT_SECONDS",
    "SHARD_TIMEOUT_EXIT_CODE",
    "CheckOutcome",
    "CheckSpec",
    "CommandRunner",
    "default_runner",
    "default_worker_count",
    "discover_test_modules",
    "execute_check_specs",
    "format_report",
    "partition_test_modules",
    "run_check",
    "run_parallel_coverage_tests",
    "run_parallel_tests_check",
    "summarize_output_tail",
]
