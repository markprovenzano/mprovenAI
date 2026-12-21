"""Windows/PowerShell-safe quiet verification runner for gates, tests, coverage, and linters.

Prints one compact PASS line per check and surfaces full tracebacks and diagnostics only
when a check fails, keeping builder context lean across Antigravity and Grok Build sessions.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_FAIL_UNDER = 80
_MIN_PORCELAIN_LINE_LEN = 4
SCRUBBED_ENV_PREFIXES: tuple[str, ...] = ("MPROVENAI_",)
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
_RAN_TESTS_RE = re.compile(r"Ran\s+\d+\s+tests?\s+in\s+[0-9.]+s")
_TOTAL_COV_RE = re.compile(r"^TOTAL\s+.*?(\d+%)\s*$", re.MULTILINE)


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


CommandRunner = Callable[
    [Sequence[str], Path, Mapping[str, str]],
    subprocess.CompletedProcess[str],
]


def resolve_repo_root(start: Path | None = None) -> Path:
    """Return the repository root containing ``pyproject.toml``."""
    base = (start or Path(__file__).resolve().parent.parent).resolve()
    return base


def resolve_python_executable(repo_root: Path) -> str:
    """Prefer the project ``.venv`` Python across Windows and POSIX, else ``sys.executable``."""
    candidates = (
        repo_root / ".venv" / "Scripts" / "python.exe",
        repo_root / ".venv" / "bin" / "python",
    )
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return sys.executable


def scrub_live_env_overrides(
    env: Mapping[str, str],
    *,
    prefixes: Sequence[str] = SCRUBBED_ENV_PREFIXES,
) -> dict[str, str]:
    """Remove live workstation override variables so offline unit tests stay isolated."""
    upper_prefixes = tuple(str(prefix).upper() for prefix in prefixes if str(prefix))
    return {
        key: value
        for key, value in env.items()
        if not any(key.upper().startswith(prefix) for prefix in upper_prefixes)
    }


def build_check_env(
    repo_root: Path,
    base_env: Mapping[str, str] | None = None,
    *,
    scrub_mprovenai: bool = False,
) -> dict[str, str]:
    """Construct a UTF-8, ``PYTHONPATH=src`` environment dictionary without shell syntax."""
    raw_env = dict(os.environ if base_env is None else base_env)
    env = scrub_live_env_overrides(raw_env) if scrub_mprovenai else raw_env
    src_dir = str((repo_root / "src").resolve())
    existing = env.get("PYTHONPATH", "").strip()
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing}" if existing else src_dir
    env["PYTHONUTF8"] = "1"
    return env


def discover_fast_test_targets(
    repo_root: Path,
    *,
    git_runner: CommandRunner | None = None,
) -> list[str]:
    """Select changed ``tests/test_*.py`` files for ``--fast`` mode, or a compact core set."""
    candidates: list[str] = []
    exec_fn = git_runner or _default_runner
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


def _default_runner(
    argv: Sequence[str], cwd: Path, env: Mapping[str, str]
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
    )


def run_check(
    spec: CheckSpec,
    *,
    cwd: Path,
    env: Mapping[str, str],
    runner: CommandRunner | None = None,
) -> CheckOutcome:
    """Run all commands in ``spec`` quietly, returning full diagnostics only on failure."""
    exec_fn = runner or _default_runner
    effective_env = scrub_live_env_overrides(env) if spec.scrub_live_env else env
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
                name=spec.name,
                passed=False,
                returncode=int(proc.returncode),
                elapsed_seconds=round(time.monotonic() - started, 2),
                summary_tail=f"exit {proc.returncode}",
                failure_output=combined_fail,
            )
    return CheckOutcome(
        name=spec.name,
        passed=True,
        returncode=0,
        elapsed_seconds=round(time.monotonic() - started, 2),
        summary_tail=summarize_output_tail(spec.name, "\n".join(out_parts), "\n".join(err_parts)),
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


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the CLI parser for ``scripts/quiet_checks.py``."""
    parser = argparse.ArgumentParser(
        description="Run gates, unittest -q with coverage, and linters with compact output."
    )
    parser.add_argument(
        "--only",
        action="append",
        choices=list(ALL_CHECK_NAMES),
        default=[],
        help="Run only the selected check name(s) (repeatable).",
    )
    parser.add_argument("--skip-gates", action="store_true", help="Omit run_gates.")
    parser.add_argument("--skip-tests", action="store_true", help="Omit unittest and coverage.")
    parser.add_argument(
        "--skip-linters", action="store_true", help="Omit ruff, mypy, vulture, deptry."
    )
    parser.add_argument(
        "--test-target",
        action="append",
        default=[],
        help="Targeted unittest module or path executed quietly with -q (repeatable).",
    )
    parser.add_argument(
        "--fail-under",
        type=int,
        default=DEFAULT_FAIL_UNDER,
        help=f"Minimum coverage percentage (default: {DEFAULT_FAIL_UNDER}).",
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        help="Fast local mode: run gates, linters, and no-coverage targeted unittest.",
    )
    parser.add_argument(
        "--json", action="store_true", dest="json_output", help="Emit compact JSON."
    )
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


def _execute_specs(
    specs: Sequence[CheckSpec],
    *,
    cwd: Path,
    env: Mapping[str, str],
    runner: CommandRunner | None,
    parallel: bool,
) -> list[CheckOutcome]:
    if not parallel or runner is not None or len(specs) <= 1:
        return [run_check(spec, cwd=cwd, env=env, runner=runner) for spec in specs]
    with ThreadPoolExecutor(max_workers=min(4, len(specs))) as pool:
        futures = [pool.submit(run_check, spec, cwd=cwd, env=env, runner=None) for spec in specs]
        return [fut.result() for fut in futures]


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
    env = build_check_env(root)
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
    outcomes = _execute_specs(specs, cwd=root, env=env, runner=runner, parallel=fast)
    total_elapsed = round(time.monotonic() - started, 2)
    if args.json_output:
        payload: dict[str, Any] = {
            "passed": all(item.passed for item in outcomes),
            "elapsed_seconds": total_elapsed,
            "checks": [
                {
                    "name": item.name,
                    "passed": item.passed,
                    "returncode": item.returncode,
                    "elapsed_seconds": item.elapsed_seconds,
                    "summary_tail": item.summary_tail,
                    "failure_output": item.failure_output,
                }
                for item in outcomes
            ],
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(format_report(outcomes, total_elapsed=total_elapsed))
    return 0 if all(item.passed for item in outcomes) else 1


if __name__ == "__main__":
    raise SystemExit(main())
