"""Per-module test timing persistence, LPT bin-packing, sysmon probe, and shard timing runner."""

from __future__ import annotations

import argparse
import inspect
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Any, cast

DEFAULT_TEST_TIMINGS_PATH = Path("ledger/test_timings.json")
_MIN_SYSMON_PYTHON = (3, 12)
_MIN_SYSMON_BRANCH_PYTHON = (3, 14)
_TIMINGS_RUNNER_SCRIPT = Path(__file__).resolve()
_RAN_COUNT_RE = re.compile(r"Ran\s+(\d+)\s+tests?\s+in\s+[0-9.]+s")


@dataclass(frozen=True)
class ShardResult:
    """Captured result, coverage file, and optional module timings for one test shard."""

    index: int
    cov_path: Path
    timings_file: Path | None
    modules: tuple[str, ...]
    elapsed: float
    timed_out: bool
    proc: subprocess.CompletedProcess[str]


def build_shard_argv(
    index: int, mods: tuple[str, ...], ctx: Mapping[str, Any]
) -> tuple[tuple[str, ...], Path | None]:
    """Build coverage-wrapped shard command, recording per-module timings when requested."""
    core_args: tuple[str, ...] = tuple(ctx.get("coverage_core_args") or ())
    base = (str(ctx["python_exe"]), "-m", "coverage", "run", *core_args)
    if bool(ctx.get("record_module_timings")):
        t_file = Path(str(ctx["tmp_dir"])) / f"timings.worker{index}.json"
        return (
            *base,
            str(_TIMINGS_RUNNER_SCRIPT),
            "--timings-out",
            str(t_file),
            "--repo-root",
            str(ctx["repo_root"]),
            *mods,
        ), t_file
    return (*base, "-m", "unittest", "-q", *mods), None


def format_shard_progress(result: ShardResult, total: int) -> str:
    """Format one compact shard progress line."""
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


def collect_shard_timings(results: Sequence[ShardResult]) -> dict[str, float]:
    """Collect per-module timings written by worker shards."""
    collected: dict[str, float] = {}
    for item in results:
        if item.timings_file is not None and item.timings_file.is_file():
            collected.update(load_test_timings(item.timings_file))
    return collected


def build_failed_shards_process(
    failed: Sequence[ShardResult], total: int, python_exe: str
) -> subprocess.CompletedProcess[str]:
    """Return diagnostics strictly from failing or timed-out shards, suppressing passing stdout."""
    blocks: list[str] = []
    for item in failed:
        label = f"=== shard {item.index + 1}/{total} ({', '.join(item.modules)}) ==="
        detail = "\n".join(
            p.rstrip() for p in (item.proc.stdout, item.proc.stderr) if p and p.strip()
        )
        blocks.append(f"{label}\n{detail}" if detail else label)
    first = failed[0].proc
    args = list(first.args) if first.args else [python_exe]
    return subprocess.CompletedProcess(args, int(first.returncode), "", "\n\n".join(blocks))


def load_test_timings(path: Path) -> dict[str, float]:
    """Read persisted per-module test durations from ``path`` if present and valid."""
    if not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    raw = parsed["modules"] if isinstance(parsed, Mapping) and "modules" in parsed else parsed
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, float] = {}
    for key, val in raw.items():
        clean = str(key).strip().replace("\\", "/")
        if clean and isinstance(val, int | float) and not isinstance(val, bool) and float(val) >= 0:
            out[clean] = round(float(val), 4)
    return out


def save_test_timings(path: Path, updates: Mapping[str, float]) -> None:
    """Atomically merge and persist per-module durations strictly outside ``catalogs/``."""
    if not updates:
        return
    if "catalogs" in [part.lower() for part in path.resolve().parts]:
        raise ValueError(f"test timings path must stay outside catalogs/: {path}")
    merged = load_test_timings(path)
    for key, val in updates.items():
        clean = str(key).strip().replace("\\", "/")
        if clean and isinstance(val, int | float) and not isinstance(val, bool) and float(val) >= 0:
            merged[clean] = round(float(val), 4)
    payload = {"version": 1, "modules": dict(sorted(merged.items()))}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def partition_test_modules_balanced(
    modules: Sequence[str],
    workers: int,
    *,
    timings: Mapping[str, float] | None = None,
) -> list[list[str]]:
    """Use longest-job-first bin-packing when timings exist, else round-robin."""
    clean = [str(item).strip().replace("\\", "/") for item in modules if str(item).strip()]
    if not clean:
        return []
    width = max(1, min(int(workers), len(clean)))
    known = [float(timings[m]) for m in clean if timings and m in timings] if timings else []
    if not known:
        shards: list[list[str]] = [[] for _ in range(width)]
        for index, module in enumerate(clean):
            shards[index % width].append(module)
        return [shard for shard in shards if shard]
    default_dur = max(0.05, float(median(known)))
    weights = {m: float(timings[m]) if timings and m in timings else default_dur for m in clean}
    ordered = sorted(clean, key=lambda m: (-weights[m], m))
    bins: list[tuple[float, list[str]]] = [(0.0, []) for _ in range(width)]
    for mod in ordered:
        lightest_idx = min(range(width), key=lambda idx: (bins[idx][0], len(bins[idx][1]), idx))
        load, bucket = bins[lightest_idx]
        bucket.append(mod)
        bins[lightest_idx] = (load + weights[mod], bucket)
    return [bucket for _load, bucket in bins if bucket]


def _pyproject_enables_branch_coverage(repo_root: Path) -> bool:
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        return False
    try:
        text = pyproject.read_text(encoding="utf-8")
    except OSError:
        return False
    return "branch = true" in text


def detect_coverage_core_args(
    python_exe: str,
    repo_root: Path,
    env: Mapping[str, str],
    *,
    version_info: tuple[int, int] | None = None,
    runner: Any = None,
) -> tuple[str, ...]:
    """Return ``('--core=sysmon',)`` when Python 3.12+ and coverage support it cleanly."""
    ver = version_info or (sys.version_info.major, sys.version_info.minor)
    if ver < _MIN_SYSMON_PYTHON:
        return ()
    if _pyproject_enables_branch_coverage(repo_root) and ver < _MIN_SYSMON_BRANCH_PYTHON:
        return ()
    try:
        if runner is not None:
            proc = runner((python_exe, "-m", "coverage", "run", "--help"), repo_root, env)
        else:
            proc = subprocess.run(
                [python_exe, "-m", "coverage", "run", "--help"],
                cwd=str(repo_root),
                env=dict(env),
                shell=False,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
    except (OSError, subprocess.SubprocessError):
        return ()
    help_text = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    return ("--core=sysmon",) if proc.returncode == 0 and "--core" in help_text else ()


def format_profile_table(timings: Mapping[str, float], *, top_n: int = 10) -> str:
    """Format the top-N slowest test modules for ``scripts/quiet_checks.py --profile-tests``."""
    if not timings:
        return "Test profile: no module timings recorded."
    rows = sorted(timings.items(), key=lambda pair: (-float(pair[1]), pair[0]))
    total = sum(float(val) for _k, val in rows)
    lines = [
        f"Top {min(top_n, len(rows))} slowest test modules ({len(rows)} modules, sum={total:.2f}s):"
    ]
    for rank, (mod, secs) in enumerate(rows[: max(1, int(top_n))], start=1):
        pct = (100.0 * float(secs) / total) if total > 0 else 0.0
        lines.append(f"  {rank:2d}. {secs:6.2f}s ({pct:4.1f}%)  {mod}")
    return "\n".join(lines)


def _module_rel_from_test(test: Any, repo_root: Path) -> str:
    cls = test.__class__
    try:
        src = inspect.getsourcefile(cls)
        if src:
            return Path(src).resolve().relative_to(repo_root.resolve()).as_posix()
    except (OSError, TypeError, ValueError):
        pass
    mod_name = str(getattr(cls, "__module__", "")).strip()
    if mod_name:
        return mod_name.replace(".", "/") + ".py"
    return "unknown"


def _run_timed_shard_cli(argv: Sequence[str] | None = None) -> int:
    """Execute unittest modules inside a shard while recording per-module wall-clock durations."""
    import unittest  # noqa: PLC0415

    parser = argparse.ArgumentParser(description="Run one timed unittest shard.")
    parser.add_argument("--timings-out", required=True)
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("modules", nargs="+")
    args = parser.parse_args(list(argv) if argv is not None else None)
    root = Path(args.repo_root).resolve()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    mod_totals: dict[str, float] = {m.replace("\\", "/"): 0.0 for m in args.modules}
    starts: dict[str, float] = {}

    class _TimingResult(unittest.TextTestResult):
        def startTest(self, test: unittest.TestCase) -> None:  # noqa: N802
            starts[test.id()] = time.monotonic()
            super().startTest(test)

        def stopTest(self, test: unittest.TestCase) -> None:  # noqa: N802
            elapsed = max(0.0, time.monotonic() - starts.pop(test.id(), time.monotonic()))
            rel = _module_rel_from_test(test, root)
            mod_totals[rel] = round(mod_totals.get(rel, 0.0) + elapsed, 4)
            super().stopTest(test)

    loader = unittest.defaultTestLoader
    suite = unittest.TestSuite()
    for raw_mod in args.modules:
        mod_path = Path(raw_mod)
        dotted = (
            mod_path.with_suffix("").as_posix().replace("/", ".")
            if raw_mod.endswith(".py")
            else raw_mod
        )
        suite.addTests(loader.loadTestsFromName(dotted))
    runner = unittest.TextTestRunner(verbosity=1, resultclass=cast(Any, _TimingResult))
    result = runner.run(suite)
    out_path = Path(args.timings_out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(mod_totals, indent=2, sort_keys=True), encoding="utf-8")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(_run_timed_shard_cli())


__all__ = [
    "DEFAULT_TEST_TIMINGS_PATH",
    "ShardResult",
    "build_failed_shards_process",
    "build_shard_argv",
    "collect_shard_timings",
    "detect_coverage_core_args",
    "format_profile_table",
    "format_shard_progress",
    "load_test_timings",
    "partition_test_modules_balanced",
    "save_test_timings",
]
