"""Offline ``eval_sweep --project-analytics`` CLI helpers."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .project import project_eval_analytics
from .reward_loop import calibrate_income_reach_rewards


def add_analytics_projection_args(parser: Any) -> None:
    """Register analytics warehouse projection flags on an ``eval_sweep`` parser."""
    parser.add_argument(
        "--project-analytics",
        action="store_true",
        help="Project eval traces into the derived analytics warehouse offline.",
    )
    parser.add_argument(
        "--analytics-db",
        default=None,
        help="Optional warehouse path outside catalogs/ (defaults to ledger/analytics/).",
    )
    parser.add_argument(
        "--parquet-out",
        default=None,
        help="Optional Parquet export directory used when the DuckDB backend is active.",
    )


def add_reward_calibration_args(parser: Any) -> None:
    """Register offline income-reach reward calibration flags on an ``eval_sweep`` parser."""
    parser.add_argument(
        "--calibrate-rewards",
        action="store_true",
        help="Calibrate bounded income-reach rewards offline from analytics warehouse views.",
    )
    parser.add_argument(
        "--reach-outcomes",
        default=None,
        help="Optional redacted JSON/JSONL delayed actual-outcome log outside catalogs/.",
    )
    parser.add_argument(
        "--calibration-out",
        default=None,
        help="Optional redacted reward-calibration JSON output path outside catalogs/.",
    )
    parser.add_argument(
        "--outcome-profile",
        default=None,
        help="Optional named outcome profile from catalogs/telemetry.json or 'off' (Eval Lab).",
    )
    parser.add_argument(
        "--harness",
        choices=["dev", "prod"],
        default=None,
        help="Optional harness selector: dev (Eval Lab, technical only) or prod (Work Mode).",
    )


def format_analytics_projection_summary(report: Mapping[str, Any]) -> str:
    """Render a compact redacted summary card for analytics warehouse projection."""
    tables = report.get("tables_refreshed") or ()
    views = report.get("views_refreshed") or ()
    lines = [
        "=== mprovenAI Eval Analytics Projection ===",
        (
            f"Rows ingested: {int(report.get('rows_ingested') or 0)} | "
            f"Deduplicated: {int(report.get('rows_deduplicated') or 0)} | "
            f"Read: {int(report.get('rows_read') or 0)}"
        ),
        f"Tables refreshed: {len(tables)} | Views refreshed: {len(views)}",
        f"Warehouse: {report.get('analytics_db')}",
        "Catalogs mutated: False",
    ]
    return "\n".join(lines)


def format_reward_calibration_summary(report: Mapping[str, Any]) -> str:
    """Render a compact redacted summary card for offline income-reach reward calibration."""
    bounds = report.get("safety_bounds")
    bounds_map = bounds if isinstance(bounds, Mapping) else {}
    min_r = float(bounds_map.get("min_reward", -10.0))
    max_r = float(bounds_map.get("max_reward", 100.0))
    max_delta = float(bounds_map.get("max_weight_delta", 0.15))
    profile_name = str(report.get("outcome_profile") or "off")
    mode_label = str(report.get("mode_label") or "Eval Lab")
    skipped_unspec = int(report.get("skipped_unspecified_slots") or 0)
    lines = [
        "=== mprovenAI Outcome Reward Calibration ===",
        f"Outcome profile: {profile_name} ({mode_label})",
        (
            f"Slots calibrated: {int(report.get('slots_calibrated') or 0)} | "
            f"Actual outcomes loaded: {int(report.get('outcomes_loaded') or 0)} | "
            f"Policy: {report.get('policy_version')}"
        ),
        f"Safety bounds: reward [{min_r:.2f}, {max_r:.2f}] | max_weight_delta {max_delta:.3f}",
        f"Warehouse: {report.get('analytics_db')}",
        f"Calibration output: {report.get('calibration_output_path')}",
        "Catalogs mutated: False",
    ]
    if skipped_unspec > 0:
        lines.insert(3, f"Skipped unspecified slots: {skipped_unspec}")
    return "\n".join(lines)


def handle_analytics_projection_cli(args: Any, *, catalogs_dir: Path | None = None) -> int:
    """Execute ``--project-analytics`` and print JSON or the compact summary card."""
    report = project_eval_analytics(
        trajectory_input=getattr(args, "trajectory_input", None),
        analytics_db=getattr(args, "analytics_db", None),
        parquet_out=getattr(args, "parquet_out", None),
        catalogs_dir=catalogs_dir,
    )
    if getattr(args, "json_output", False):
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_analytics_projection_summary(report))
    return 0 if report.get("status") == "ok" else 1


def handle_reward_calibration_cli(args: Any, *, catalogs_dir: Path | None = None) -> int:
    """Execute ``--calibrate-rewards`` and print JSON or the compact summary card."""
    report = calibrate_income_reach_rewards(
        analytics_db=getattr(args, "analytics_db", None),
        reach_outcomes=getattr(args, "reach_outcomes", None),
        calibration_out=getattr(args, "calibration_out", None),
        outcome_profile=getattr(args, "outcome_profile", None),
        harness_id=getattr(args, "harness", None),
        catalogs_dir=catalogs_dir,
    )
    if getattr(args, "json_output", False):
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_reward_calibration_summary(report))
    return 0 if report.get("status") in {"ok", "empty"} else 1
