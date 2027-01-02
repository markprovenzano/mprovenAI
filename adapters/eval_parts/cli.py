"""Command-line entrypoint for ``python -m adapters.eval_sweep``."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from adapters.analytics_parts.cli import (
    add_analytics_projection_args,
    add_reward_calibration_args,
    handle_analytics_projection_cli,
    handle_reward_calibration_cli,
)
from adapters.eval_parts.benchmarks.gate_ratchet_rollout import (
    add_gate_ratchet_args,
    handle_gate_ratchet_cli,
)
from adapters.eval_parts.benchmarks.golden_trajectories import (
    add_golden_trajectory_args,
    handle_golden_trajectory_cli,
)
from adapters.eval_parts.benchmarks.trace_regression import (
    add_trace_regression_args,
    handle_trace_regression_cli,
)
from adapters.eval_parts.canaries.silent_drift import sync_benchmark_baseline_and_silent_drift
from adapters.eval_parts.canaries.verifier_bias import (
    add_verifier_bias_args,
    handle_verifier_bias_cli,
)
from adapters.eval_parts.execution.runner import (
    DEFAULT_MAX_CONCURRENCY,
    VALID_SWEEP_SCOPES,
    run_eval_sweep,
)
from adapters.eval_parts.scheduling.cases import DEFAULT_MAX_CASES
from adapters.eval_parts.scheduling.exploration import (
    DEFAULT_EXPLORE_MAX_CANDIDATES,
    DEFAULT_EXPLORE_SPLIT,
)
from adapters.eval_parts.scheduling.exploration_pools import (
    add_eval_exploration_args,
    extract_eval_explore_kwargs,
)
from adapters.eval_parts.scoring.digest import (
    digest_trajectory_jsonl,
    format_actionable_scoreboard,
    write_routing_feedback_json,
)
from adapters.eval_parts.scoring.public_snapshot import (
    add_public_snapshot_args,
    handle_public_snapshot_cli,
)
from adapters.model_check_parts.reports import _ensure_safe_output_path
from adapters.model_check_parts.routing import (
    DEFAULT_ROUTING_FEEDBACK_PATH,
    isolated_default_feedback_path,
)

DEFAULT_EVAL_TRACE_PATH = Path("ledger/eval_traces.jsonl")

EVAL_TRACE_PATH_ENV = "MPROVEN_EVAL_TRACE_PATH"


def build_eval_sweep_arg_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for ``python -m adapters.eval_sweep``."""
    parser = argparse.ArgumentParser(
        description=(
            "Run concurrent multi-slot eval sweeps with VRAM-safe local serialization, "
            "actionable scoreboards, and empirical routing-feedback digests."
        )
    )
    parser.add_argument(
        "--scope",
        choices=sorted(VALID_SWEEP_SCOPES),
        default="all",
        help="Target slot scope discovered dynamically from runtime doctor (default: all).",
    )
    parser.add_argument(
        "--slot",
        action="append",
        default=[],
        help="Explicit model slot ID to evaluate, including paused slots (repeatable).",
    )
    parser.add_argument(
        "--variant",
        action="append",
        default=[],
        metavar="SLOT_ID=UPSTREAM_MODEL",
        help="Evaluate an alternate upstream model behind an existing catalog slot (repeatable).",
    )
    parser.add_argument(
        "--checker-slot",
        default=None,
        help="Optional fixed mismatch-checker slot ID (defaults to a distinct ready slot).",
    )
    parser.add_argument(
        "--rotate-checker",
        action="store_true",
        help="Rotate checker assignments so every ready slot is also evaluated as checker.",
    )
    parser.add_argument(
        "--passes",
        type=int,
        default=1,
        help="Number of sweep passes per slot and eval case (default: 1).",
    )
    parser.add_argument(
        "--max-concurrency",
        type=int,
        default=DEFAULT_MAX_CONCURRENCY,
        help="Max concurrent cloud worker threads; local slots remain serialized (default: 4).",
    )
    parser.add_argument(
        "--include-roles",
        action="store_true",
        help="Add deterministic eval cases parameterized dynamically from catalogs/roles.json.",
    )
    parser.add_argument(
        "--include-skills",
        action="store_true",
        help="Add deterministic eval cases from non-core/planned catalogs/skills.json entries.",
    )
    parser.add_argument(
        "--include-formats",
        action="store_true",
        help="Add format-compliance and tool-contract eval cases from catalogs/ read-only.",
    )
    parser.add_argument(
        "--reviewer-canaries",
        action="store_true",
        help="Run paired poisoned/clean reviewer canaries (baseline and skill-assisted).",
    )
    parser.add_argument(
        "--job-timeout-seconds",
        type=float,
        default=None,
        help="Optional per-job timeout in seconds isolating slow cloud calls.",
    )
    parser.add_argument(
        "--targeting",
        choices=["coverage", "uniform"],
        default=None,
        help="Eval mode: coverage (default with history) or uniform (otherwise/pinned).",
    )
    parser.add_argument("--max-cases", type=int, default=DEFAULT_MAX_CASES, help="Max cases/pass.")
    parser.add_argument("--benchmark", action="store_true", help="Run golden benchmark cases.")
    parser.add_argument("--suite", default=None, help="Golden benchmark suite_id.")
    parser.add_argument(
        "--split",
        choices=["all", "dev", "held_out"],
        default="dev",
        help="Benchmark split partition: dev (default), frozen held_out, or all.",
    )
    parser.add_argument("--save-baseline", action="store_true", help="Save a redacted baseline.")
    parser.add_argument("--trajectory-log", default=None, help="Redacted JSONL trajectory path.")
    parser.add_argument(
        "--no-trajectory-log", action="store_true", help="Skip default live trace persistence."
    )
    for flag, hlp in (
        ("--digest-only", "Offline JSONL trajectory digest path."),
        ("--since", "Filter --digest-only by relative window (24h, 7d, 30m) or ISO-8601 UTC."),
        ("--feedback-out", "Redacted routing_feedback JSON path."),
        ("--secret-backend", "Preferred secret backend adapter ID."),
    ):
        parser.add_argument(flag, default=None, help=hlp)
    for flag, hlp in (
        ("--active-only", "Filter --digest-only to active canonical catalog slots and variants."),
        ("--include-variants", "Include eval_variant_ rows."),
        ("--probe-quarantined", "Include quarantined slots."),
    ):
        parser.add_argument(flag, action="store_true", help=hlp)
    budget_flags = (
        ("--max-iterations", int, "Hard cap on total eval sweep iterations."),
        ("--max-retries", int, "Hard cap on retry/repair calls."),
        ("--max-wall-clock", float, "Hard wall-clock seconds ceiling."),
        ("--max-latency-ms", int, "Hard single-call latency cap in ms."),
        ("--max-tokens", int, "Hard cumulative input+output token budget."),
        ("--max-cost-usd", float, "Hard cumulative USD spend budget."),
        ("--max-consecutive-failures", int, "Consecutive failures halting the sweep."),
    )
    for flag, arg_type, help_text in budget_flags:
        parser.add_argument(flag, type=arg_type, default=None, help=help_text)
    add_eval_exploration_args(
        parser,
        default_split=DEFAULT_EXPLORE_SPLIT,
        default_max_candidates=DEFAULT_EXPLORE_MAX_CANDIDATES,
    )
    add_golden_trajectory_args(parser)
    add_gate_ratchet_args(parser)
    add_trace_regression_args(parser)
    add_verifier_bias_args(parser)
    add_analytics_projection_args(parser)
    add_reward_calibration_args(parser)
    add_public_snapshot_args(parser)
    parser.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON report.")
    return parser


def _benchmark_feedback_target(explicit: str | None) -> str | None:
    """Prefer an explicit path, otherwise the isolated live routing-feedback ledger."""
    if explicit:
        return explicit
    live = isolated_default_feedback_path(DEFAULT_ROUTING_FEEDBACK_PATH)
    return str(live) if live is not None else None


def _benchmark_trace_target(
    explicit: str | None,
    *,
    benchmarking: bool = False,
    reviewer_canaries: bool = False,
    no_trajectory_log: bool = False,
) -> str | None:
    """Default live CLI eval sweeps to ``ledger/eval_traces.jsonl`` outside tests."""
    del benchmarking, reviewer_canaries
    if explicit:
        return explicit
    if no_trajectory_log:
        return None
    override = os.environ.get(EVAL_TRACE_PATH_ENV, "").strip()
    if override:
        return override
    if "unittest" in sys.modules:
        return None
    return str(DEFAULT_EVAL_TRACE_PATH)


def _persist_feedback_if_requested(
    report: dict[str, Any], feedback_out: str | None, *, catalogs_dir: Path | None = None
) -> None:
    """Write ``report['routing_feedback']`` outside ``catalogs/`` when ``feedback_out`` is set."""
    if not feedback_out:
        return
    report["feedback_output_path"] = write_routing_feedback_json(
        report.get("routing_feedback", {}), feedback_out, catalogs_dir=catalogs_dir
    )


def _emit_cli_output(report: dict[str, Any], *, json_output: bool) -> None:
    """Print either full redacted JSON or the compact plain-English scoreboard card."""
    print(
        json.dumps(report, indent=2, sort_keys=True)
        if json_output
        else format_actionable_scoreboard(report)
    )


def _extract_eval_budget_overrides(args: argparse.Namespace) -> dict[str, Any]:
    keys = (
        ("max_iterations", "max_iterations"),
        ("max_retries", "max_retries"),
        ("max_wall_clock", "max_wall_clock_seconds"),
        ("max_latency_ms", "max_latency_ms"),
        ("max_tokens", "max_total_tokens"),
        ("max_cost_usd", "max_cost_usd"),
        ("max_consecutive_failures", "halt_on_consecutive_failures"),
    )
    overrides = {dst: val for src, dst in keys if (val := getattr(args, src, None)) is not None}
    return {"budget_config": overrides} if overrides else {}


def _extract_sweep_extra_kwargs(args: argparse.Namespace) -> dict[str, Any]:
    extra = {
        **_extract_eval_budget_overrides(args),
        **extract_eval_explore_kwargs(
            args,
            default_split=DEFAULT_EXPLORE_SPLIT,
            default_max_candidates=DEFAULT_EXPLORE_MAX_CANDIDATES,
        ),
    }
    if getattr(args, "reviewer_canaries", False):
        extra["include_reviewer_canaries"] = True
    if getattr(args, "include_formats", False):
        extra["include_formats"] = True
    if getattr(args, "job_timeout_seconds", None) is not None:
        extra["job_timeout_seconds"] = float(args.job_timeout_seconds)
    if getattr(args, "targeting", None) is not None:
        extra["targeting"] = str(args.targeting)
    return extra


def _dispatch_offline_cli_modes(
    args: argparse.Namespace, *, catalogs_dir: Path | None
) -> int | None:
    """Dispatch zero-network offline eval modes ahead of live sweep execution."""
    if getattr(args, "golden_trajectories", False):
        return handle_golden_trajectory_cli(args)
    if getattr(args, "gate_ratchet_canaries", False):
        return handle_gate_ratchet_cli(args, catalogs_dir=catalogs_dir)
    if getattr(args, "verifier_bias", False):
        default_src = os.environ.get(EVAL_TRACE_PATH_ENV, "").strip() or DEFAULT_EVAL_TRACE_PATH
        return handle_verifier_bias_cli(args, default_source=default_src, catalogs_dir=catalogs_dir)
    if getattr(args, "extract_regressions", None):
        return handle_trace_regression_cli(args, catalogs_dir=catalogs_dir)
    if args.digest_only:
        report = digest_trajectory_jsonl(
            args.digest_only,
            include_variants=bool(args.include_variants),
            since=getattr(args, "since", None),
            active_only=bool(getattr(args, "active_only", False)),
            catalogs_dir=catalogs_dir,
        )
        _persist_feedback_if_requested(report, args.feedback_out, catalogs_dir=catalogs_dir)
        _emit_cli_output(report, json_output=bool(args.json_output))
        return 0 if report.get("status") == "ok" else 1
    return None


def main(
    argv: Sequence[str] | None = None,
    *,
    sweep_runner: Any = None,
    catalogs_dir: Path | None = None,
) -> int:
    """CLI entrypoint running live multi-slot sweeps or offline trajectory digests."""
    args = build_eval_sweep_arg_parser().parse_args(list(argv) if argv is not None else None)
    if args.feedback_out:
        _ensure_safe_output_path(args.feedback_out, catalogs_dir=catalogs_dir)
    if getattr(args, "project_analytics", False):
        return handle_analytics_projection_cli(args, catalogs_dir=catalogs_dir)
    if getattr(args, "calibrate_rewards", False):
        return handle_reward_calibration_cli(args, catalogs_dir=catalogs_dir)
    if getattr(args, "export_public_snapshot", False):
        return handle_public_snapshot_cli(args, catalogs_dir=catalogs_dir)
    offline_rc = _dispatch_offline_cli_modes(args, catalogs_dir=catalogs_dir)
    if offline_rc is not None:
        return offline_rc

    benchmarking = bool(args.benchmark or args.suite)
    reviewer_canaries = bool(getattr(args, "reviewer_canaries", False))
    trace_target = _benchmark_trace_target(
        args.trajectory_log,
        benchmarking=benchmarking,
        reviewer_canaries=reviewer_canaries,
        no_trajectory_log=bool(getattr(args, "no_trajectory_log", False)),
    )
    runner = sweep_runner or run_eval_sweep
    extra_kw = _extract_sweep_extra_kwargs(args)
    report = dict(
        runner(
            scope=args.scope,
            explicit_slots=args.slot,
            variants=args.variant,
            checker_slot_id=args.checker_slot,
            rotate_checker=bool(args.rotate_checker),
            passes=int(args.passes),
            max_concurrency=int(args.max_concurrency),
            include_roles=bool(args.include_roles),
            include_skills=bool(args.include_skills),
            max_cases=int(args.max_cases),
            trajectory_log_path=trace_target,
            preferred_secret_backend=args.secret_backend,
            benchmark=benchmarking,
            suite_id=args.suite,
            split=str(args.split),
            catalogs_dir=catalogs_dir,
            probe_quarantined=bool(getattr(args, "probe_quarantined", False)),
            **extra_kw,
        )
    )
    if benchmarking:
        sync_benchmark_baseline_and_silent_drift(report, save=bool(args.save_baseline))
    fb_target = _benchmark_feedback_target(args.feedback_out) if benchmarking else args.feedback_out
    _persist_feedback_if_requested(report, fb_target, catalogs_dir=catalogs_dir)
    _emit_cli_output(report, json_output=bool(args.json_output))
    return 0 if report.get("status") == "ok" else 1


__all__ = [
    "build_eval_sweep_arg_parser",
    "main",
]
