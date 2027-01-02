"""Shadow gate-ratchet canary evaluation and rollout readiness reporting."""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.eval_parts.benchmarks.benchmarks import (
    DEFAULT_EVAL_BENCHMARKS_PATH,
    DEFAULT_EVAL_BENCHMARKS_SCHEMA,
    load_eval_benchmarks,
)
from adapters.eval_parts.benchmarks.golden_trajectories import (
    DEFAULT_GOLDEN_TRAJECTORIES_PATH,
    DEFAULT_GOLDEN_TRAJECTORY_SCHEMA,
    load_golden_trajectories,
    load_recorded_traces,
)
from adapters.model_check_parts.reports import _ensure_safe_output_path
from mprovenAI.harness.gate_ratchet_canaries import (
    CanaryEvaluator,
    build_shadow_evaluation_summary,
    evaluate_gate_ratchet_canaries,
)
from mprovenAI.harness.runtime_policy import redact_payload_values

DEFAULT_GATE_RATCHET_LOG_PATH = Path("ledger/gate_ratchet_shadow.jsonl")

GATE_RATCHET_LOG_ENV = "MPROVEN_GATE_RATCHET_LOG_PATH"


def resolve_gate_ratchet_log_path(
    explicit_path: Path | str | None = None, *, workspace_root: Path | None = None
) -> Path | None:
    """Resolve optional JSONL shadow-rollout audit path without mutating live files in tests."""
    if explicit_path is not None and str(explicit_path).strip():
        return Path(str(explicit_path).strip())
    if env_val := os.environ.get(GATE_RATCHET_LOG_ENV, "").strip():
        return Path(env_val)
    return (
        None
        if "unittest" in sys.modules
        else (workspace_root or Path(".")) / DEFAULT_GATE_RATCHET_LOG_PATH
    )


def append_gate_ratchet_shadow_log(
    report: Mapping[str, Any], log_path: Path | str | None, *, catalogs_dir: Path | None = None
) -> str | None:
    """Append one redacted shadow-mode rollout record strictly outside ``catalogs/``."""
    if log_path is None:
        return None
    target = _ensure_safe_output_path(log_path, catalogs_dir=catalogs_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    record = redact_payload_values(
        {
            "timestamp_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "status": report.get("status"),
            "rollout_mode": "shadow",
            "total_candidates": report.get("total_candidates", 0),
            "promoted_gate_ids": list(report.get("promoted_gate_ids") or ()),
            "held_gate_ids": list(report.get("held_gate_ids") or ()),
            "catalogs_mutated": False,
        },
        redact_pii=True,
    )
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")
    return str(target)


def _parse_candidate_file(src: Path) -> list[dict[str, Any]]:
    if not src.is_file():
        raise FileNotFoundError(f"gate ratchet candidate file not found: {src}")
    parsed = json.loads(src.read_text(encoding="utf-8"))
    if isinstance(parsed, Mapping) and isinstance(parsed.get("gate_ratchet_canaries"), list):
        return [dict(item) for item in parsed["gate_ratchet_canaries"] if isinstance(item, Mapping)]
    if isinstance(parsed, Mapping):
        return [dict(parsed)]
    if isinstance(parsed, list):
        return [dict(item) for item in parsed if isinstance(item, Mapping)]
    raise ValueError(f"expected JSON object or list in {src}")


def load_gate_ratchet_canaries(
    *,
    benchmarks_path: Path = DEFAULT_EVAL_BENCHMARKS_PATH,
    schema_path: Path = DEFAULT_EVAL_BENCHMARKS_SCHEMA,
    candidate_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Load canary fixture contracts from an external candidate JSON file or benchmark catalog."""
    if candidate_path is not None:
        return _parse_candidate_file(Path(candidate_path))
    catalog = load_eval_benchmarks(benchmarks_path, schema_path)
    return [
        dict(item)
        for item in catalog.get("gate_ratchet_canaries") or ()
        if isinstance(item, Mapping)
    ]


def _select_golden_traces(
    golden_trajectories: Sequence[Mapping[str, Any]] | None,
    *,
    traces_by_id: Mapping[str, Mapping[str, Any]] | None,
    split: str,
    golden_catalog_path: Path,
    golden_schema_path: Path,
) -> list[dict[str, Any]]:
    """Load golden trajectories filtered by split and overlay supplied recorded traces."""
    raw_list: Sequence[Mapping[str, Any]] = (
        golden_trajectories
        if golden_trajectories is not None
        else (
            load_golden_trajectories(golden_catalog_path, golden_schema_path).get("trajectories")
            or ()
        )
    )
    wanted = (split or "all").strip().lower()
    selected: list[dict[str, Any]] = []
    for item in raw_list:
        if not isinstance(item, Mapping):
            continue
        if wanted not in {"", "all", str(item.get("split") or "dev").strip().lower()}:
            continue
        entry = dict(item)
        tid = str(entry.get("trajectory_id") or "").strip()
        if isinstance(traces_by_id, Mapping) and tid in traces_by_id:
            entry["reference_trace"] = dict(traces_by_id[tid])
        selected.append(entry)
    return selected


def _candidate_gate_from_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    default_id = str(entry.get("target_gate") or entry.get("canary_id") or "candidate")
    default_type = str(entry.get("gate_type") or "")
    raw_cand = entry.get("candidate_gate")
    if isinstance(raw_cand, Mapping):
        return {"check_id": default_id, "gate_type": default_type, **dict(raw_cand)}
    return {"check_id": default_id, "gate_type": default_type}


def _rollout_recommendations(results: Sequence[Mapping[str, Any]]) -> list[str]:
    recs: list[str] = []
    for row in results:
        gate_id = str(row.get("target_gate") or "candidate_gate")
        if row.get("promotion_decision") == "promote":
            recs.append(
                f"[GATE_RATCHET_PROMOTE_READY] {gate_id}: cleared shadow-mode pass/fail canaries "
                f"(FP={float(row.get('false_positive_rate') or 0.0):.0%}, "
                f"FN={float(row.get('false_negative_rate') or 0.0):.0%}, "
                f"golden_fp={int(row.get('golden_trajectory_false_positives') or 0)})."
            )
        else:
            reasons = (
                "; ".join(str(r) for r in (row.get("hold_reasons") or ())) or "threshold breach"
            )
            recs.append(f"[GATE_RATCHET_HOLD] {gate_id}: held in shadow mode ({reasons}).")
    return recs


def _evaluate_canary_entries(
    active_entries: Sequence[Mapping[str, Any]],
    golden: Sequence[Mapping[str, Any]],
    *,
    evaluators_by_gate: Mapping[str, CanaryEvaluator] | None,
    base_dir: Path,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for entry in active_entries:
        cand_gate = _candidate_gate_from_entry(entry)
        gate_id = str(cand_gate.get("check_id") or "")
        outcome = evaluate_gate_ratchet_canaries(
            cand_gate,
            entry,
            golden_trajectories=golden,
            base_dir=base_dir,
            evaluator=(evaluators_by_gate or {}).get(gate_id),
        )
        outcome["canary_id"] = str(entry.get("canary_id") or gate_id)
        outcome["shadow_evaluation"] = build_shadow_evaluation_summary(outcome)
        results.append(outcome)
    return results


def _resolve_active_canaries(
    canary_entries: Sequence[Mapping[str, Any]] | None,
    *,
    benchmarks_path: Path,
    benchmarks_schema_path: Path,
    candidate_path: Path | str | None,
) -> list[dict[str, Any]]:
    entries = (
        [dict(item) for item in canary_entries]
        if canary_entries is not None
        else load_gate_ratchet_canaries(
            benchmarks_path=benchmarks_path,
            schema_path=benchmarks_schema_path,
            candidate_path=candidate_path,
        )
    )
    active = [e for e in entries if str(e.get("status") or "active").lower() != "paused"]
    if not active:
        raise ValueError("gate ratchet canary selection matched zero candidate entries")
    return active


def evaluate_shadow_gate_rollout(  # noqa: PLR0913
    *,
    canary_entries: Sequence[Mapping[str, Any]] | None = None,
    golden_trajectories: Sequence[Mapping[str, Any]] | None = None,
    traces_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    split: str = "all",
    benchmarks_path: Path = DEFAULT_EVAL_BENCHMARKS_PATH,
    benchmarks_schema_path: Path = DEFAULT_EVAL_BENCHMARKS_SCHEMA,
    golden_catalog_path: Path = DEFAULT_GOLDEN_TRAJECTORIES_PATH,
    golden_schema_path: Path = DEFAULT_GOLDEN_TRAJECTORY_SCHEMA,
    candidate_path: Path | str | None = None,
    evaluators_by_gate: Mapping[str, CanaryEvaluator] | None = None,
    base_dir: Path = Path("."),
    log_path: Path | str | None = None,
    catalogs_dir: Path | None = None,
) -> dict[str, Any]:
    """Evaluate candidate deterministic gate ratchets in shadow mode against canaries and traces."""
    started = time.monotonic()
    active_entries = _resolve_active_canaries(
        canary_entries,
        benchmarks_path=benchmarks_path,
        benchmarks_schema_path=benchmarks_schema_path,
        candidate_path=candidate_path,
    )
    golden = _select_golden_traces(
        golden_trajectories,
        traces_by_id=traces_by_id,
        split=split,
        golden_catalog_path=golden_catalog_path,
        golden_schema_path=golden_schema_path,
    )
    results = _evaluate_canary_entries(
        active_entries, golden, evaluators_by_gate=evaluators_by_gate, base_dir=base_dir
    )
    promoted = [str(r["target_gate"]) for r in results if r["promotion_decision"] == "promote"]
    held = [str(r["target_gate"]) for r in results if r["promotion_decision"] != "promote"]
    report: dict[str, Any] = {
        "status": "ok" if not held else "held",
        "mode": "gate_ratchet_shadow_rollout",
        "rollout_mode": "shadow",
        "split": split,
        "elapsed_ms": max(0, int((time.monotonic() - started) * 1000)),
        "total_candidates": len(results),
        "promoted_count": len(promoted),
        "held_count": len(held),
        "promoted_gate_ids": promoted,
        "held_gate_ids": held,
        "golden_trajectories_evaluated": len(golden),
        "results": results,
        "recommendations": _rollout_recommendations(results),
        "catalogs_mutated": False,
    }
    redacted = dict(redact_payload_values(report, redact_pii=True))
    redacted["log_path"] = append_gate_ratchet_shadow_log(
        redacted, resolve_gate_ratchet_log_path(log_path), catalogs_dir=catalogs_dir
    )
    return redacted


def format_gate_ratchet_rollout_report(report: Mapping[str, Any]) -> str:
    """Render one compact redacted summary card for shadow-mode gate-ratchet evaluation."""
    redacted = dict(redact_payload_values(report, redact_pii=True))
    lines = [
        "=== mprovenAI Gate-Ratchet Shadow-Mode Rollout ===",
        f"Status: {redacted.get('status', 'unknown')} "
        f"| Promotable: {int(redacted.get('promoted_count') or 0)}/"
        f"{int(redacted.get('total_candidates') or 0)} "
        f"| Held: {int(redacted.get('held_count') or 0)} "
        f"| Golden traces: {int(redacted.get('golden_trajectories_evaluated') or 0)}",
    ]
    for row in redacted.get("results") or ():
        if not isinstance(row, Mapping):
            continue
        badge = "PROMOTE" if row.get("promotion_decision") == "promote" else "HOLD"
        lines.append(
            f"- [{badge}] {row.get('target_gate')} (canary={row.get('canary_id')}) "
            f"FP={float(row.get('false_positive_rate') or 0.0):.0%} "
            f"FN={float(row.get('false_negative_rate') or 0.0):.0%} "
            f"golden_fp={int(row.get('golden_trajectory_false_positives') or 0)}"
        )
        lines.extend(f"    hold: {reason}" for reason in row.get("hold_reasons") or ())
    if log_p := str(redacted.get("log_path") or "").strip():
        lines.append(f"Shadow log: {log_p}")
    lines.append(f"Elapsed: {int(redacted.get('elapsed_ms') or 0)}ms | Catalogs mutated: False")
    return "\n".join(lines)


def add_gate_ratchet_args(parser: Any) -> None:
    """Register shadow-mode gate-ratchet canary flags on an ``eval_sweep`` CLI parser."""
    parser.add_argument(
        "--gate-ratchet-canaries",
        action="store_true",
        help="Run shadow-mode gate-ratchet canaries.",
    )
    parser.add_argument(
        "--ratchet-candidate", default=None, help="Candidate gate-ratchet canary JSON file."
    )
    parser.add_argument(
        "--ratchet-log", default=None, help="Redacted JSONL shadow rollout log outside catalogs/."
    )


def handle_gate_ratchet_cli(args: Any, *, catalogs_dir: Path | None = None) -> int:
    """Execute ``--gate-ratchet-canaries`` CLI flow, print report, and return exit code."""
    trace_in = getattr(args, "trajectory_input", None)
    traces = load_recorded_traces(trace_in) if trace_in else None
    report = evaluate_shadow_gate_rollout(
        traces_by_id=traces,
        split=str(getattr(args, "split", "all") or "all"),
        candidate_path=getattr(args, "ratchet_candidate", None),
        log_path=getattr(args, "ratchet_log", None),
        catalogs_dir=catalogs_dir,
    )
    output = (
        json.dumps(report, indent=2, sort_keys=True)
        if getattr(args, "json_output", False)
        else format_gate_ratchet_rollout_report(report)
    )
    print(output)
    return 0 if report.get("status") == "ok" else 1


__all__ = [
    "DEFAULT_GATE_RATCHET_LOG_PATH",
    "GATE_RATCHET_LOG_ENV",
    "add_gate_ratchet_args",
    "append_gate_ratchet_shadow_log",
    "evaluate_shadow_gate_rollout",
    "format_gate_ratchet_rollout_report",
    "handle_gate_ratchet_cli",
    "load_gate_ratchet_canaries",
    "resolve_gate_ratchet_log_path",
]
