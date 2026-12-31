"""Windows/PowerShell-safe quiet verification runner for gates, tests, coverage, and linters.

Prints one compact PASS line per check and surfaces full tracebacks and diagnostics only
when a check fails, keeping builder context lean across Antigravity and Grok Build sessions.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.quiet_checks_core import resolve_git_common_repo_root  # noqa: E402
from scripts.quiet_checks_parallel import (  # noqa: E402
    DEFAULT_SHARD_TIMEOUT_SECONDS,
    CheckOutcome,
    CheckSpec,
    default_runner,
    default_worker_count,
    execute_check_specs,
    format_report,
    run_parallel_coverage_tests,
)
from scripts.quiet_checks_parallel import run_check as _run_check_impl  # noqa: E402
from scripts.quiet_checks_timings import (  # noqa: E402
    DEFAULT_TEST_TIMINGS_PATH,
    format_profile_table,
    load_test_timings,
)

DEFAULT_FAIL_UNDER = 80
_MIN_PORCELAIN_LINE_LEN = 4
SCRUBBED_ENV_PREFIXES: tuple[str, ...] = ("MPROVENAI_",)
SCRUBBED_ENV_NAMES: tuple[str, ...] = ("BW_SESSION",)
FAST_FALLBACK_TEST_TARGETS: tuple[str, ...] = (
    "tests/test_projection_and_validation.py",
    "tests/test_budget_shared_pools_and_quiet_runner.py",
)
ALL_CHECK_NAMES: tuple[str, ...] = (
    "gates",
    "tests",
    "ruff_format",
    "ruff_check",
    "mypy",
    "vulture",
    "deptry",
)
CommandRunner = Callable[
    [Sequence[str], Path, Mapping[str, str]],
    subprocess.CompletedProcess[str],
]


def resolve_repo_root(start: Path | None = None) -> Path:
    """Return the repository root containing ``pyproject.toml``."""
    return (start or Path(__file__).resolve().parent.parent).resolve()


def resolve_python_executable(repo_root: Path) -> str:
    """Prefer local or worktree common-dir ``.venv`` Python, else ``sys.executable``."""
    roots = [repo_root]
    if (common_root := resolve_git_common_repo_root(repo_root)) and common_root != repo_root:
        roots.append(common_root)
    for root in roots:
        for candidate in (
            root / ".venv" / "Scripts" / "python.exe",
            root / ".venv" / "bin" / "python",
        ):
            if candidate.is_file():
                return str(candidate)
    return sys.executable


def scrub_live_env_overrides(
    env: Mapping[str, str],
    *,
    prefixes: Sequence[str] = SCRUBBED_ENV_PREFIXES,
    names: Sequence[str] = SCRUBBED_ENV_NAMES,
) -> dict[str, str]:
    """Remove live workstation override variables so offline unit tests stay isolated."""
    upper_prefixes = tuple(str(prefix).upper() for prefix in prefixes if str(prefix))
    upper_names = {str(name).upper() for name in names if str(name)}
    return {
        key: value
        for key, value in env.items()
        if key.upper() not in upper_names
        and not any(key.upper().startswith(prefix) for prefix in upper_prefixes)
    }


def build_check_env(
    repo_root: Path,
    base_env: Mapping[str, str] | None = None,
    *,
    scrub_mprovenai: bool = False,
    python_exe: str | None = None,
) -> dict[str, str]:
    """Construct a UTF-8, ``PYTHONPATH=src``, ``.venv``-PATH-injected environment dictionary."""
    raw_env = dict(os.environ if base_env is None else base_env)
    env = scrub_live_env_overrides(raw_env) if scrub_mprovenai else raw_env
    src_dir = str((repo_root / "src").resolve())
    existing = env.get("PYTHONPATH", "").strip()
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing}" if existing else src_dir
    env["PYTHONUTF8"] = "1"
    active_py = python_exe or resolve_python_executable(repo_root)
    bin_dir = str(Path(os.path.abspath(active_py)).parent)
    path_key = next((k for k in env if k.upper() == "PATH"), "PATH")
    existing_path = env.get(path_key, "").strip()
    if existing_path:
        first = existing_path.split(os.pathsep)[0].strip().rstrip("/\\")
        if os.path.normcase(first) != os.path.normcase(bin_dir.rstrip("/\\")):
            env[path_key] = f"{bin_dir}{os.pathsep}{existing_path}"
    else:
        env[path_key] = bin_dir
    return env


def discover_fast_test_targets(
    repo_root: Path,
    *,
    git_runner: CommandRunner | None = None,
) -> list[str]:
    """Select changed ``tests/test_*.py`` files for ``--fast`` mode, or a compact core set."""
    candidates: list[str] = []
    exec_fn = git_runner or default_runner
    try:
        proc = exec_fn(("git", "status", "--porcelain"), repo_root, os.environ)
        if proc.returncode == 0 and proc.stdout:
            for raw_line in proc.stdout.splitlines():
                if len(raw_line) < _MIN_PORCELAIN_LINE_LEN:
                    continue
                path_text = raw_line[3:].strip().split(" -> ")[-1].strip().strip('"')
                norm = path_text.replace("\\", "/")
                if (
                    norm.startswith("tests/test_")
                    and norm.endswith(".py")
                    and (repo_root / norm).is_file()
                ):
                    candidates.append(norm)
    except OSError:
        candidates = []
    if candidates:
        return sorted(dict.fromkeys(candidates))
    return [rel for rel in FAST_FALLBACK_TEST_TARGETS if (repo_root / rel).is_file()]


def build_check_specs(
    python_exe: str,
    *,
    selected: Sequence[str] | None = None,
    test_targets: Sequence[str] = (),
    fail_under: int = DEFAULT_FAIL_UNDER,
    fast: bool = False,
) -> list[CheckSpec]:
    """Assemble ordered verification specs honoring optional selection, fast mode, and targets."""
    clean_targets = [str(t).strip() for t in test_targets if str(t).strip()]
    if clean_targets:
        test_cmds: tuple[tuple[str, ...], ...] = (
            (python_exe, "-m", "unittest", "-q", *clean_targets),
        )
    elif fast:
        test_cmds = ((python_exe, "-m", "unittest", "discover", "-s", "tests", "-q"),)
    else:
        test_cmds = (
            (
                python_exe,
                "-m",
                "coverage",
                "run",
                "-m",
                "unittest",
                "discover",
                "-s",
                "tests",
                "-q",
            ),
            (python_exe, "-m", "coverage", "report", f"--fail-under={int(fail_under)}"),
        )
    ruff_fmt_cmd = (
        (python_exe, "-m", "ruff", "format", "--check", "--no-cache")
        if fast
        else (python_exe, "-m", "ruff", "format", "--check")
    )
    catalog: dict[str, CheckSpec] = {
        "gates": CheckSpec("gates", ((python_exe, "-m", "mprovenAI.harness.run_gates"),)),
        "tests": CheckSpec("tests", test_cmds, scrub_live_env=True),
        "ruff_format": CheckSpec("ruff_format", (ruff_fmt_cmd,)),
        "ruff_check": CheckSpec("ruff_check", ((python_exe, "-m", "ruff", "check"),)),
        "mypy": CheckSpec("mypy", ((python_exe, "-m", "mypy", "src", "adapters", "tests"),)),
        "vulture": CheckSpec("vulture", ((python_exe, "-m", "vulture", "src", "adapters"),)),
        "deptry": CheckSpec("deptry", ((python_exe, "-m", "deptry", "."),)),
    }
    order = tuple(selected) if selected else ALL_CHECK_NAMES
    return [catalog[name] for name in order if name in catalog]


def _default_runner(
    argv: Sequence[str], cwd: Path, env: Mapping[str, str]
) -> subprocess.CompletedProcess[str]:
    return default_runner(argv, cwd, env)


def run_check(
    spec: CheckSpec,
    *,
    cwd: Path,
    env: Mapping[str, str],
    runner: CommandRunner | None = None,
) -> CheckOutcome:
    """Run all commands in ``spec`` quietly, returning full diagnostics only on failure."""
    return _run_check_impl(
        spec, cwd=cwd, env=env, runner=runner, scrub_env=scrub_live_env_overrides
    )


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the CLI parser for ``scripts/quiet_checks.py``."""
    parser = argparse.ArgumentParser(
        description="Run gates, unittest -q with coverage, and linters with compact output."
    )
    parser.add_argument("--only", action="append", choices=list(ALL_CHECK_NAMES), default=[])
    parser.add_argument("--skip-gates", action="store_true")
    parser.add_argument("--skip-tests", action="store_true")
    parser.add_argument("--skip-linters", action="store_true")
    parser.add_argument("--test-target", action="append", default=[])
    parser.add_argument("--fail-under", type=int, default=DEFAULT_FAIL_UNDER)
    parser.add_argument("--fast", action="store_true")
    parser.add_argument("--serial", action="store_true")
    parser.add_argument("--workers", type=int, default=0)
    parser.add_argument("--shard-timeout", type=int, default=DEFAULT_SHARD_TIMEOUT_SECONDS)
    parser.add_argument("--profile-tests", action="store_true")
    parser.add_argument("--json", action="store_true", dest="json_output")
    return parser


def _select_check_names(args: argparse.Namespace) -> list[str]:
    if args.only:
        return list(dict.fromkeys(args.only))
    names = list(ALL_CHECK_NAMES)
    if args.skip_gates:
        names = [n for n in names if n != "gates"]
    if args.skip_tests:
        names = [n for n in names if n != "tests"]
    if args.skip_linters:
        names = [n for n in names if n in {"gates", "tests"}]
    return names


def _run_profile_tests(  # noqa: PLR0913
    root: Path,
    python_exe: str,
    env: Mapping[str, str],
    *,
    workers: int,
    fail_under: int,
    shard_timeout: float,
    json_output: bool,
    runner: CommandRunner | None,
) -> int:
    timings_path = root / DEFAULT_TEST_TIMINGS_PATH
    timings = load_test_timings(timings_path)
    if not timings:
        proc = run_parallel_coverage_tests(
            python_exe=python_exe,
            repo_root=root,
            env=scrub_live_env_overrides(env),
            fail_under=fail_under,
            workers=workers,
            runner=runner or default_runner,
            shard_timeout_seconds=shard_timeout,
            emit_progress=not json_output,
            timings_path=timings_path,
            record_timings=True,
        )
        if proc.returncode != 0:
            print(proc.stderr or proc.stdout)
            return 1
        timings = load_test_timings(timings_path)
    if json_output:
        ranked = sorted(timings.items(), key=lambda pair: (-float(pair[1]), pair[0]))[:10]
        payload = {"top_slowest": [{"module": m, "seconds": s} for m, s in ranked]}
        print(json.dumps(payload, indent=2))
    else:
        print(format_profile_table(timings, top_n=10))
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    repo_root: Path | None = None,
    runner: CommandRunner | None = None,
) -> int:
    """Execute selected quiet verification checks and return 0 when all pass."""
    args = build_arg_parser().parse_args(list(argv) if argv is not None else None)
    root = resolve_repo_root(repo_root)
    python_exe = resolve_python_executable(root)
    env = build_check_env(root, python_exe=python_exe)
    workers = int(args.workers) if int(args.workers) > 0 else default_worker_count()
    if bool(args.profile_tests):
        return _run_profile_tests(
            root,
            python_exe,
            env,
            workers=workers,
            fail_under=int(args.fail_under),
            shard_timeout=float(args.shard_timeout),
            json_output=bool(args.json_output),
            runner=runner,
        )
    fast = bool(args.fast)
    targets = list(args.test_target)
    if fast and not targets:
        targets = discover_fast_test_targets(root, git_runner=runner)
    specs = build_check_specs(
        python_exe,
        selected=_select_check_names(args),
        test_targets=targets,
        fail_under=int(args.fail_under),
        fast=fast,
    )
    started = time.monotonic()
    outcomes = execute_check_specs(
        specs,
        cwd=root,
        env=env,
        runner=runner,
        parallel=fast,
        python_exe=python_exe,
        fail_under=int(args.fail_under),
        workers=workers,
        serial_tests=bool(args.serial) or fast or bool(targets),
        scrub_env=scrub_live_env_overrides,
        shard_timeout_seconds=float(args.shard_timeout),
        emit_progress=not bool(args.json_output),
    )
    total_elapsed = round(time.monotonic() - started, 2)
    if args.json_output:
        payload: dict[str, Any] = {
            "passed": all(item.passed for item in outcomes),
            "elapsed_seconds": total_elapsed,
            "checks": [item.__dict__ for item in outcomes],
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(format_report(outcomes, total_elapsed=total_elapsed))
    return 0 if all(item.passed for item in outcomes) else 1


if __name__ == "__main__":
    raise SystemExit(main())
