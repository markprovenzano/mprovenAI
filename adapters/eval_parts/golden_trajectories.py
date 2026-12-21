"""Deterministic full-run golden trajectory loader, evaluator, and report card."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import redact_payload_values
from mprovenAI.harness.validate import load_schema, validate_payload

from .golden_trajectory_checks import (
    check_final_diff,
    check_final_state,
    check_redaction_and_budget,
    check_retrieved_context,
    check_state_path,
    check_tool_calls,
    normalize_run_trace,
)
from .golden_trajectory_trace import load_recorded_traces

DEFAULT_GOLDEN_TRAJECTORIES_PATH = Path("catalogs/golden_trajectories.json")
DEFAULT_GOLDEN_TRAJECTORY_SCHEMA = Path("catalogs/schemas/golden_trajectory.json")


def load_golden_trajectories(
    path: Path = DEFAULT_GOLDEN_TRAJECTORIES_PATH,
    schema_path: Path = DEFAULT_GOLDEN_TRAJECTORY_SCHEMA,
) -> dict[str, Any]:
    """Load and strictly validate ``catalogs/golden_trajectories.json``."""
    loaded, err = load_catalog_payload(path)
    if err is not None or not isinstance(loaded, Mapping):
        raise ValueError(err or f"expected golden trajectories catalog at {path}")
    schema = load_schema(schema_path)
    errors = validate_payload(dict(loaded), schema)
    if errors:
        raise ValueError("; ".join(errors))
    seen: set[str] = set()
    entries = list(loaded["trajectories"])
    for item in entries:
        tid = str(item["trajectory_id"]).strip()
        if tid in seen:
            raise ValueError(f"duplicate trajectory_id {tid!r}")
        seen.add(tid)
    return {
        "schema_version": str(loaded.get("schema_version") or "0.1.0"),
        "schema_maturity": str(loaded.get("schema_maturity") or "provisional"),
        "trajectories": entries,
    }


def evaluate_golden_trajectory(
    spec: Mapping[str, Any],
    raw_trace: Mapping[str, Any],
) -> dict[str, Any]:
    """Evaluate one recorded, synthetic, or live run trace against a golden trajectory contract."""
    assertions = spec.get("assertions")
    if not isinstance(assertions, Mapping):
        raise ValueError(f"golden trajectory {spec.get('trajectory_id')!r} missing assertions")
    trace = normalize_run_trace(raw_trace)
    checks: list[dict[str, Any]] = []
    if isinstance(tc := assertions.get("tool_calls"), Mapping):
        check_tool_calls(tc, trace, checks)
    if isinstance(rc := assertions.get("retrieved_context"), Mapping):
        check_retrieved_context(rc, trace, checks)
    if isinstance(sp := assertions.get("state_path"), str) and sp.strip():
        check_state_path(sp, trace, checks)
    if isinstance(fd := assertions.get("final_diff"), Mapping):
        check_final_diff(fd, trace, checks)
    check_redaction_and_budget(assertions, trace, checks)
    check_final_state(str(assertions["final_state"]), trace, checks)
    failed = [c["check_id"] for c in checks if not c["passed"]]
    result: dict[str, Any] = {
        "trajectory_id": str(spec["trajectory_id"]),
        "title": str(spec.get("title") or spec["trajectory_id"]),
        "domain": str(spec.get("domain") or "general"),
        "split": str(spec.get("split") or "dev"),
        "passed": bool(checks) and not failed,
        "failed_assertions": failed,
        "checks": checks,
        "observed": {
            "tool_calls": trace["tool_calls"],
            "retrieved_paths": trace["retrieved_paths"],
            "projection_tokens": trace["projection_tokens"],
            "state_path": "->".join(trace["state_transitions"]),
            "touched_files": trace["touched_files"],
            "changed_lines": trace["changed_lines"],
            "total_tokens": trace["total_tokens"],
            "cost_usd": trace["cost_usd"],
            "wall_clock_ms": trace["wall_clock_ms"],
            "final_state": trace["final_state"],
        },
    }
    return dict(redact_payload_values(result, redact_pii=True))


def _filter_specs(
    catalog: Mapping[str, Any],
    *,
    trajectory_ids: Sequence[str],
    split: str,
) -> list[Mapping[str, Any]]:
    wanted_ids = {str(item).strip() for item in trajectory_ids if str(item).strip()}
    wanted_split = (split or "all").strip().lower()
    selected: list[Mapping[str, Any]] = []
    for item in catalog.get("trajectories") or ():
        if not isinstance(item, Mapping):
            continue
        tid = str(item.get("trajectory_id") or "").strip()
        if wanted_ids and tid not in wanted_ids:
            continue
        item_split = str(item.get("split") or "dev").strip().lower()
        if wanted_split not in {"", "all", item_split}:
            continue
        selected.append(item)
    return selected


def _missing_trace_result(spec: Mapping[str, Any]) -> dict[str, Any]:
    msg = "Supplied trace input lacked a record for this trajectory_id."
    return {
        "trajectory_id": str(spec["trajectory_id"]),
        "title": str(spec.get("title") or spec["trajectory_id"]),
        "domain": str(spec.get("domain") or "general"),
        "split": str(spec.get("split") or "dev"),
        "passed": False,
        "failed_assertions": ["trace_missing"],
        "checks": [
            {"check_id": "trace_missing", "category": "trace_input", "passed": False, "detail": msg}
        ],
        "observed": {},
    }


def _aggregate_domain_stats(results: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    by_domain: dict[str, dict[str, Any]] = {}
    for row in results:
        dom = str(row["domain"])
        bucket = by_domain.setdefault(dom, {"total": 0, "passed": 0})
        bucket["total"] += 1
        bucket["passed"] += int(bool(row["passed"]))
    for bucket in by_domain.values():
        bucket["pass_rate"] = (
            round(bucket["passed"] / bucket["total"], 4) if bucket["total"] else 0.0
        )
    return by_domain


def _suite_recommendations(results: Sequence[Mapping[str, Any]], passed_count: int) -> list[str]:
    total = len(results)
    if passed_count == total:
        return [
            f"[GOLDEN_TRAJECTORY_PASS] All {total} golden trajectory contracts "
            "passed deterministically."
        ]
    return [
        f"[TRAJECTORY_REGRESSION] {r['trajectory_id']}: failed {', '.join(r['failed_assertions'])}."
        for r in results
        if not r["passed"]
    ]


def _evaluate_spec_with_source(
    spec: Mapping[str, Any], traces_by_id: Mapping[str, Mapping[str, Any]] | None
) -> dict[str, Any]:
    tid = str(spec["trajectory_id"])
    trace = (
        traces_by_id.get(tid) if isinstance(traces_by_id, Mapping) else spec.get("reference_trace")
    )
    if isinstance(trace, Mapping):
        return evaluate_golden_trajectory(spec, trace)
    return _missing_trace_result(spec)


def evaluate_golden_trajectory_suite(  # noqa: PLR0913
    catalog: Mapping[str, Any] | None = None,
    traces_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    trajectory_ids: Sequence[str] = (),
    split: str = "all",
    catalog_path: Path = DEFAULT_GOLDEN_TRAJECTORIES_PATH,
    schema_path: Path = DEFAULT_GOLDEN_TRAJECTORY_SCHEMA,
) -> dict[str, Any]:
    """Evaluate selected golden trajectory contracts offline against supplied/reference traces."""
    started = time.monotonic()
    loaded = (
        catalog
        if isinstance(catalog, Mapping)
        else load_golden_trajectories(catalog_path, schema_path)
    )
    specs = _filter_specs(loaded, trajectory_ids=trajectory_ids, split=split)
    if not specs:
        raise ValueError(f"golden trajectory selection ({split}) matched zero trajectories")
    results = [_evaluate_spec_with_source(spec, traces_by_id) for spec in specs]
    passed_count = sum(1 for r in results if r["passed"])
    total = len(results)
    report: dict[str, Any] = {
        "status": "ok" if passed_count == total else "failed",
        "mode": "golden_trajectories",
        "split": split,
        "trace_source": "supplied" if isinstance(traces_by_id, Mapping) else "catalog_reference",
        "elapsed_ms": max(0, int((time.monotonic() - started) * 1000)),
        "total_trajectories": total,
        "passed_trajectories": passed_count,
        "pass_rate": round(passed_count / total, 4) if total else 0.0,
        "by_domain": _aggregate_domain_stats(results),
        "results": results,
        "recommendations": _suite_recommendations(results, passed_count),
        "catalogs_mutated": False,
    }
    return dict(redact_payload_values(report, redact_pii=True))


def format_golden_trajectory_report(report: Mapping[str, Any]) -> str:
    """Render one compact, redacted plain-English summary card for golden trajectory evaluation."""
    redacted = dict(redact_payload_values(report, redact_pii=True))
    total = int(redacted.get("total_trajectories") or 0)
    passed = int(redacted.get("passed_trajectories") or 0)
    rate = float(redacted.get("pass_rate") or 0.0)
    src = redacted.get("trace_source", "catalog_reference")
    split = redacted.get("split", "all")
    lines = [
        "=== mprovenAI Golden Trajectory Evaluation ===",
        f"Status: {redacted.get('status', 'unknown')} | Passed: {passed}/{total} ({rate:.0%}) "
        f"| Source: {src} | Split: {split}",
    ]
    for row in redacted.get("results") or ():
        if not isinstance(row, Mapping):
            continue
        state = "PASS" if row.get("passed") else "FAIL"
        failed = row.get("failed_assertions") or ()
        suffix = f" (failed: {', '.join(str(x) for x in failed)})" if failed else ""
        raw_obs = row.get("observed")
        obs: Mapping[str, Any] = raw_obs if isinstance(raw_obs, Mapping) else {}
        lines.append(
            f"- [{state}] {row.get('trajectory_id')} [{row.get('domain')}/{row.get('split')}] "
            f"state={obs.get('final_state', '-')}{suffix}"
        )
    lines.append(f"Elapsed: {int(redacted.get('elapsed_ms') or 0)}ms | Catalogs mutated: False")
    lines.append("Run with --json for full redacted assertion breakdown.")
    return "\n".join(lines)


def add_golden_trajectory_args(parser: Any) -> None:
    """Register golden trajectory evaluation flags on an ``eval_sweep`` CLI parser."""
    parser.add_argument(
        "--golden-trajectories",
        action="store_true",
        help="Evaluate full-run golden trajectory assertions offline against traces.",
    )
    parser.add_argument(
        "--trajectory-input",
        default=None,
        help="Optional .json or .jsonl path of recorded/live run traces to grade.",
    )
    parser.add_argument(
        "--trajectory-id",
        action="append",
        default=[],
        help="Filter golden trajectory evaluation to specific trajectory_id(s) (repeatable).",
    )


def run_golden_trajectory_cli(args: Any) -> tuple[dict[str, Any], int]:
    """Execute ``--golden-trajectories`` CLI flow and return ``(report, exit_code)``."""
    traces = load_recorded_traces(args.trajectory_input) if args.trajectory_input else None
    wanted_ids = list(getattr(args, "trajectory_id", ()) or ())
    split_val = "all" if wanted_ids else str(getattr(args, "split", "all") or "all")
    report = evaluate_golden_trajectory_suite(
        traces_by_id=traces,
        trajectory_ids=wanted_ids,
        split=split_val,
    )
    return report, 0 if report.get("status") == "ok" else 1


def handle_golden_trajectory_cli(args: Any) -> int:
    """Execute ``--golden-trajectories`` CLI flow, print JSON or summary card, and return code."""
    report, exit_code = run_golden_trajectory_cli(args)
    if getattr(args, "json_output", False):
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_golden_trajectory_report(report))
    return exit_code


__all__ = [
    "DEFAULT_GOLDEN_TRAJECTORIES_PATH",
    "DEFAULT_GOLDEN_TRAJECTORY_SCHEMA",
    "add_golden_trajectory_args",
    "evaluate_golden_trajectory",
    "evaluate_golden_trajectory_suite",
    "format_golden_trajectory_report",
    "handle_golden_trajectory_cli",
    "load_golden_trajectories",
    "load_recorded_traces",
    "normalize_run_trace",
    "run_golden_trajectory_cli",
]
