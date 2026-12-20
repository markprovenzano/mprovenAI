"""Trajectory digestion and routing-feedback snapshot generation."""

from __future__ import annotations

import json
import statistics
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.model_check_parts.reports import _ensure_safe_output_path
from mprovenAI.harness.runtime_policy import redact_payload_values

from .metrics import VARIANT_STEP_PREFIX, trajectory_to_run_record
from .pareto import attach_finops_profile
from .scoreboard import (
    UNRELIABLE_PASS_FLOOR,
    derive_actionable_recommendations,
    format_actionable_scoreboard,
)
from .taxonomy import attach_taxonomy_and_cost


def _safe_float(value: Any) -> float:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def _safe_int(value: Any) -> int:
    return (
        max(0, int(value)) if isinstance(value, int | float) and not isinstance(value, bool) else 0
    )


def _is_passed_run(run: Mapping[str, Any]) -> bool:
    return (
        str(run.get("status", "")).strip() == "ok"
        and str(run.get("agreement_status", "")).strip() == "agreed"
    )


def _top_failure_reason(bucket_runs: Sequence[Mapping[str, Any]]) -> str | None:
    reasons: Counter[str] = Counter()
    for run in bucket_runs:
        if run.get("fault_owner") == "checker":
            continue
        raw = run.get("failure_reason")
        if isinstance(raw, str) and raw.strip():
            reasons[raw.strip()] += 1
    if not reasons:
        return None
    return sorted(reasons.items(), key=lambda pair: (-pair[1], pair[0]))[0][0]


def _collect_bucket_series(
    bucket_runs: Sequence[Mapping[str, Any]],
) -> tuple[int, int, int, int, int, list[int], list[int], list[int], list[float]]:
    passed = verdict_ok = rate_hits = billing_hits = checker_faults = 0
    latencies: list[int] = []
    in_tok: list[int] = []
    out_tok: list[int] = []
    rewards: list[float] = []
    for run in bucket_runs:
        is_checker_fault = run.get("fault_owner") == "checker"
        checker_faults += int(is_checker_fault)
        passed += int(_is_passed_run(run))
        verdict_ok += int(bool(run.get("verdict_valid", False)))
        if not is_checker_fault:
            rate_hits += int(bool(run.get("rate_limited", False)))
            billing_hits += int(
                bool(run.get("billing_required", False))
                or str(run.get("failure_reason") or "").strip() == "billing_required"
            )
        latencies.append(_safe_int(run.get("latency_ms")))
        in_tok.append(_safe_int(run.get("input_tokens")))
        out_tok.append(_safe_int(run.get("output_tokens")))
        if not run.get("checker_infra"):
            rewards.append(_safe_float(run.get("reward_signal")))
    return (
        passed,
        verdict_ok,
        rate_hits,
        billing_hits,
        checker_faults,
        latencies,
        in_tok,
        out_tok,
        rewards,
    )


def _aggregate_bucket(bucket_runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compute pass, verdict, latency, token, rate-limit, billing, and reward metrics."""
    count = len(bucket_runs)
    if count == 0:
        return {
            "runs": 0,
            "evaluable_runs": 0,
            "checker_fault_runs": 0,
            "passed_runs": 0,
            "pass_rate": 0.0,
            "verdict_compliance_rate": 0.0,
            "median_latency_ms": 0.0,
            "avg_input_tokens": 0.0,
            "avg_output_tokens": 0.0,
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "rate_limit_hits": 0,
            "billing_required_hits": 0,
            "avg_reward": 0.0,
            "failure_reason": None,
        }
    (
        passed,
        verdict_ok,
        rate_hits,
        billing_hits,
        checker_faults,
        latencies,
        in_tok,
        out_tok,
        rewards,
    ) = _collect_bucket_series(bucket_runs)
    evaluable = max(0, count - checker_faults)
    return {
        "runs": count,
        "evaluable_runs": evaluable,
        "checker_fault_runs": checker_faults,
        "passed_runs": passed,
        "pass_rate": round(passed / evaluable, 4) if evaluable > 0 else 0.0,
        "verdict_compliance_rate": round(verdict_ok / evaluable, 4) if evaluable > 0 else 0.0,
        "median_latency_ms": round(float(statistics.median(latencies)), 1),
        "avg_input_tokens": round(sum(in_tok) / count, 1),
        "avg_output_tokens": round(sum(out_tok) / count, 1),
        "total_input_tokens": sum(in_tok),
        "total_output_tokens": sum(out_tok),
        "rate_limit_hits": rate_hits,
        "billing_required_hits": billing_hits,
        "avg_reward": round(sum(rewards) / len(rewards), 4) if rewards else 0.0,
        "failure_reason": _top_failure_reason(bucket_runs),
    }


def _group_and_summarize(
    runs: Sequence[Mapping[str, Any]], key_name: str
) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for run in runs:
        raw = run.get(key_name)
        if isinstance(raw, str) and raw.strip():
            grouped.setdefault(raw.strip(), []).append(run)
    return {
        bid: {key_name: bid, **_aggregate_bucket(items)} for bid, items in sorted(grouped.items())
    }


def summarize_sweep_results(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate per-run sweep records by slot, case, role, and skill."""
    clean = [run for run in runs if isinstance(run, Mapping)]
    by_slot = _group_and_summarize(clean, "slot_id")
    overall = _aggregate_bucket(clean)
    return attach_taxonomy_and_cost(
        attach_finops_profile(
            {
                "total_runs": overall["runs"],
                "slots_evaluated": len(by_slot),
                "overall_pass_rate": overall["pass_rate"],
                "overall_verdict_compliance_rate": overall["verdict_compliance_rate"],
                "by_slot": by_slot,
                "by_case": _group_and_summarize(clean, "case_id"),
                "by_role": _group_and_summarize(clean, "role_id"),
                "by_skill": _group_and_summarize(clean, "skill_id"),
                "catalogs_mutated": False,
            },
            clean,
        ),
        clean,
    )


def _as_map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _slot_health(stats: Mapping[str, Any]) -> str:
    if (
        _safe_int(stats.get("billing_required_hits")) > 0
        or str(stats.get("failure_reason") or "").strip() == "billing_required"
    ):
        return "billing_required"
    if _safe_int(stats.get("rate_limit_hits")) > 0:
        return "rate_limited"
    evaluable = _safe_int(stats.get("evaluable_runs", stats.get("runs")))
    if evaluable == 0 and _safe_int(stats.get("checker_fault_runs")) > 0:
        return "healthy"
    return "degraded" if _safe_float(stats.get("pass_rate")) < UNRELIABLE_PASS_FLOOR else "healthy"


def build_routing_feedback_snapshot(
    summary: Mapping[str, Any], *, now_utc: str | None = None
) -> dict[str, Any]:
    """Convert aggregated per-slot empirical metrics into a redacted routing-feedback snapshot."""
    ts = (
        now_utc.strip()
        if isinstance(now_utc, str) and now_utc.strip()
        else datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    by_slot = _as_map(summary.get("by_slot"))
    slot_outcomes: dict[str, dict[str, Any]] = {}
    usage_models: list[dict[str, Any]] = []
    totals = [0, 0, 0]
    for slot_id, raw_stats in sorted(by_slot.items()):
        if not isinstance(raw_stats, Mapping):
            continue
        runs = _safe_int(raw_stats.get("runs"))
        in_tok = _safe_int(raw_stats.get("total_input_tokens"))
        out_tok = _safe_int(raw_stats.get("total_output_tokens"))
        rate_hits = _safe_int(raw_stats.get("rate_limit_hits"))
        billing_hits = _safe_int(raw_stats.get("billing_required_hits"))
        health = _slot_health(raw_stats)
        pass_rate = _safe_float(raw_stats.get("pass_rate"))
        totals = [totals[0] + runs, totals[1] + in_tok, totals[2] + out_tok]
        slot_outcomes[str(slot_id)] = {
            "model_id": str(slot_id),
            "sample_count": runs,
            "pass_rate": pass_rate,
            "verdict_compliance_rate": _safe_float(raw_stats.get("verdict_compliance_rate")),
            "median_latency_ms": _safe_float(raw_stats.get("median_latency_ms")),
            "avg_output_tokens": _safe_float(raw_stats.get("avg_output_tokens")),
            "avg_reward": _safe_float(raw_stats.get("avg_reward")),
            "rate_limit_hits": rate_hits,
            "rate_limited": rate_hits > 0,
            "billing_required_hits": billing_hits,
            "billing_required": billing_hits > 0 or health == "billing_required",
            "health_status": health,
            "failure_reason": raw_stats.get("failure_reason"),
            "estimated_cost_usd": _safe_float(raw_stats.get("estimated_cost_usd")),
            "on_pareto_frontier": bool(raw_stats.get("on_pareto_frontier")),
        }
        usage_models.append(
            {
                "model_id": str(slot_id),
                "requests": runs,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "total_tokens": in_tok + out_tok,
                "pass_rate": pass_rate,
                "rate_limit_hits": rate_hits,
                "rate_limited": rate_hits > 0,
                "billing_required_hits": billing_hits,
                "billing_required": billing_hits > 0 or health == "billing_required",
                "health_status": health,
            }
        )
    payload: dict[str, Any] = {
        "snapshot_at_utc": ts,
        "schema_maturity": "provisional",
        "source": "eval_sweep_digest",
        "slot_outcomes": slot_outcomes,
        "observed_usage": {
            "snapshot_at_utc": ts,
            "scope": "workspace",
            "total_requests": totals[0],
            "total_input_tokens": totals[1],
            "total_output_tokens": totals[2],
            "models": usage_models,
        },
        "domain_scores": summary.get("domain_scores") or {},
        "pareto_frontier": list(summary.get("pareto_frontier") or []),
        "bias_calibration": summary.get("bias_calibration") or {},
        "catalogs_mutated": False,
    }
    return dict(redact_payload_values(payload, redact_pii=True))


def digest_trajectory_jsonl(
    log_path: Path | str, *, include_variants: bool = False
) -> dict[str, Any]:
    """Read an existing JSONL trajectory log offline and build scoreboard + routing feedback."""
    started, target = time.monotonic(), Path(log_path)
    if not target.exists():
        raise FileNotFoundError(f"trajectory log path not found: {target}")
    runs, malformed, excluded_variants = [], 0, 0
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
        step_name = str(parsed.get("step_name") or "")
        if step_name.startswith(VARIANT_STEP_PREFIX) and not include_variants:
            excluded_variants += 1
            continue
        runs.append(trajectory_to_run_record(parsed))
    summary = summarize_sweep_results(runs)
    report: dict[str, Any] = {
        "status": "ok" if runs else "empty",
        "mode": "digest_only",
        "elapsed_ms": max(0, int((time.monotonic() - started) * 1000)),
        "total_runs": len(runs),
        "excluded_variant_runs": excluded_variants,
        "malformed_lines": malformed,
        "runs": runs,
        "summary": summary,
        "routing_feedback": build_routing_feedback_snapshot(summary),
        "recommendations": derive_actionable_recommendations(summary),
        "trajectory_log_path": str(target),
        "feedback_output_path": None,
        "catalogs_mutated": False,
    }
    return dict(redact_payload_values(report, redact_pii=True))


def write_routing_feedback_json(
    feedback: Mapping[str, Any], output_path: Path | str, *, catalogs_dir: Path | None = None
) -> str:
    """Persist a redacted routing-feedback snapshot strictly outside ``catalogs/``."""
    safe_target = _ensure_safe_output_path(output_path, catalogs_dir=catalogs_dir)
    safe_target.parent.mkdir(parents=True, exist_ok=True)
    redacted = dict(redact_payload_values(feedback, redact_pii=True))
    safe_target.write_text(json.dumps(redacted, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return str(safe_target)


__all__ = [
    "build_routing_feedback_snapshot",
    "derive_actionable_recommendations",
    "digest_trajectory_jsonl",
    "format_actionable_scoreboard",
    "summarize_sweep_results",
    "write_routing_feedback_json",
]
