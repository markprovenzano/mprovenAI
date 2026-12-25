"""Failure taxonomy rollup, thinking-token averages, and cost per verified success."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.runtime_policy import redact_sensitive_text

from .infra_faults import is_infra_fault_metric
from .metrics import VARIANT_STEP_PREFIX, trajectory_to_run_record


def observed_usage_block(
    ts: str, totals: list[int], models: list[dict[str, Any]]
) -> dict[str, Any]:
    """Assemble the normalized ``observed_usage`` block for routing-feedback snapshots."""
    return {
        "snapshot_at_utc": ts,
        "scope": "workspace",
        "total_requests": totals[0],
        "total_input_tokens": totals[1],
        "total_output_tokens": totals[2],
        "models": models,
    }


def parse_trajectory_jsonl_runs(
    target: Path, *, include_variants: bool = False
) -> tuple[list[dict[str, Any]], int, int]:
    """Read trajectory JSONL lines into normalized run records and malformed/variant counts."""
    runs: list[dict[str, Any]] = []
    malformed = excluded_variants = 0
    for raw_line in target.read_text(encoding="utf-8").splitlines():
        if not (clean := raw_line.strip()):
            continue
        try:
            parsed = json.loads(clean)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if not isinstance(parsed, Mapping):
            malformed += 1
            continue
        if (
            str(parsed.get("step_name") or "").startswith(VARIANT_STEP_PREFIX)
            and not include_variants
        ):
            excluded_variants += 1
            continue
        runs.append(trajectory_to_run_record(parsed))
    return runs, malformed, excluded_variants


def _num_float(value: Any) -> float:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def _num_int(value: Any) -> int:
    return (
        max(0, int(value)) if isinstance(value, int | float) and not isinstance(value, bool) else 0
    )


def _is_verified_success(run: Mapping[str, Any]) -> bool:
    if "benchmark_passed" in run:
        return bool(run.get("benchmark_passed"))
    return (
        str(run.get("status") or "").strip() == "ok"
        and str(run.get("agreement_status") or "").strip() == "agreed"
    )


def build_failure_taxonomy(runs: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Count drafter-attributed failure reasons and failed benchmark checks."""
    counts: Counter[str] = Counter()
    for run in runs:
        if run.get("fault_owner") == "checker" or run.get("checker_infra"):
            continue
        if _is_verified_success(run):
            continue
        if is_infra_fault_metric(run):
            reason = redact_sensitive_text(
                str(run.get("failure_reason") or "infra_fault").strip(),
                redact_pii=True,
            )
            counts[reason] += 1
            continue
        failed_checks = run.get("failed_checks")
        if isinstance(failed_checks, list) and failed_checks:
            for check_id in failed_checks:
                label = redact_sensitive_text(str(check_id).strip(), redact_pii=True)
                if label:
                    counts[f"rubric:{label}"] += 1
            continue
        reason = redact_sensitive_text(
            str(run.get("failure_reason") or "unclassified_failure").strip(),
            redact_pii=True,
        )
        counts[reason] += 1
    return dict(sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])))


def _slot_cost_and_thinking(
    slot_runs: Sequence[Mapping[str, Any]],
) -> tuple[float | None, float]:
    total_cost = sum(_num_float(item.get("estimated_cost_usd")) for item in slot_runs)
    successes = sum(int(_is_verified_success(item)) for item in slot_runs)
    think_vals = [_num_int(item.get("thinking_tokens")) for item in slot_runs]
    cpvs = round(total_cost / successes, 6) if successes > 0 else None
    avg_think = round(sum(think_vals) / len(think_vals), 1) if think_vals else 0.0
    return cpvs, avg_think


def attach_taxonomy_and_cost(
    summary: dict[str, Any], runs: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Attach failure taxonomy, per-slot cost per verified success, and thinking-token averages."""
    by_slot = summary.get("by_slot")
    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for run in runs:
        if slot_id := str(run.get("slot_id") or "").strip():
            grouped[slot_id].append(run)
    if isinstance(by_slot, dict):
        for slot_id, stats in by_slot.items():
            if isinstance(stats, dict):
                cpvs, avg_think = _slot_cost_and_thinking(grouped.get(str(slot_id), []))
                stats["cost_per_verified_success_usd"] = cpvs
                stats["avg_thinking_tokens"] = avg_think
    summary["failure_taxonomy"] = build_failure_taxonomy(runs)
    return summary


__all__ = [
    "attach_taxonomy_and_cost",
    "build_failure_taxonomy",
    "observed_usage_block",
    "parse_trajectory_jsonl_runs",
]
