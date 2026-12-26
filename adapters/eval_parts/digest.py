"""Trajectory digestion and routing-feedback snapshot generation."""

from __future__ import annotations

import statistics
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mprovenAI.harness.runtime_policy import redact_payload_values

from .canary_eval import summarize_skill_lift_telemetry
from .failure_reasons import top_observed_error
from .infra_faults import is_infra_fault_metric, is_neutral_exclusion_metric
from .metrics import attach_cold_load_overhead
from .pareto import attach_finops_profile
from .quarantine import EMPTY_SUMMARY_BUCKET, build_slot_feedback_rows, slot_quarantine_state
from .runtime_policy import cold_warm_latency_summary, write_routing_feedback_json
from .scoreboard import (
    UNRELIABLE_PASS_FLOOR,
    derive_actionable_recommendations,
    format_actionable_scoreboard,
)
from .taxonomy import attach_taxonomy_and_cost, observed_usage_block, parse_trajectory_jsonl_runs
from .verifier_bias import attach_verifier_bias_calibration


def _safe_float(value: Any) -> float:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def _safe_int(value: Any) -> int:
    return (
        max(0, int(value)) if isinstance(value, int | float) and not isinstance(value, bool) else 0
    )


def _is_passed_run(run: Mapping[str, Any]) -> bool:
    if run.get("benchmark_passed") is False:
        return False
    return (
        str(run.get("status", "")).strip() == "ok"
        and str(run.get("agreement_status", "")).strip() == "agreed"
    )


def _top_failure_reason(bucket_runs: Sequence[Mapping[str, Any]]) -> str | None:
    reasons = Counter(
        raw.strip()
        for run in bucket_runs
        if run.get("fault_owner") != "checker"
        and isinstance((raw := run.get("failure_reason")), str)
        and raw.strip()
    )
    return sorted(reasons.items(), key=lambda p: (-p[1], p[0]))[0][0] if reasons else None


def _is_flagged_reason(run: Mapping[str, Any], flag: str) -> bool:
    return bool(run.get(flag, False)) or str(run.get("failure_reason") or "").strip() == flag


def _collect_bucket_series(bucket_runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    passed = verdict_ok = rate_hits = billing_hits = dead_hits = transient_hits = 0
    checker_faults = infra_faults = cooling_skips = slot_timeout_skips = cap_runs = 0
    steady_passing_latencies: list[int] = []
    warm_latencies: list[int] = []
    cold_latencies: list[int] = []
    in_tok: list[int] = []
    out_tok: list[int] = []
    rewards: list[float] = []
    for run in bucket_runs:
        is_checker = run.get("fault_owner") == "checker" or bool(run.get("checker_infra"))
        is_neutral = (not is_checker) and is_neutral_exclusion_metric(run)
        is_infra = (not is_checker) and is_infra_fault_metric(run)
        checker_faults += int(is_checker)
        infra_faults += int(is_infra)
        run_passed = False
        if not is_checker:
            rate_hits += int(bool(run.get("rate_limited", False)))
            billing_hits += int(_is_flagged_reason(run, "billing_required"))
            dead_hits += int(bool(run.get("dead_model", False)))
            transient_hits += int(bool(run.get("transient_error", False)))
            cooling_skips += int(_is_flagged_reason(run, "skipped_pool_cooling"))
            slot_timeout_skips += int(_is_flagged_reason(run, "skipped_slot_timeout_cooling"))
            if not is_infra:
                cap_runs += 1
                run_passed = _is_passed_run(run)
                passed += int(run_passed)
                verdict_ok += int(bool(run.get("verdict_valid", False)))
        lat_val = _safe_int(run.get("latency_ms"))
        load_state = str(run.get("local_load_state") or "").strip()
        if lat_val > 0:
            if load_state == "cold_load" or bool(run.get("local_cold_load")):
                cold_latencies.append(lat_val)
            elif run_passed:
                steady_passing_latencies.append(lat_val)
            if load_state == "preloaded_warm":
                warm_latencies.append(lat_val)
        in_tok.append(_safe_int(run.get("input_tokens")))
        out_tok.append(_safe_int(run.get("output_tokens")))
        if not run.get("checker_infra") and not is_neutral and run.get("reward_signal") is not None:
            rewards.append(_safe_float(run.get("reward_signal")))
    return {
        "passed": passed,
        "verdict_ok": verdict_ok,
        "rate_hits": rate_hits,
        "billing_hits": billing_hits,
        "dead_hits": dead_hits,
        "transient_hits": transient_hits,
        "checker_faults": checker_faults,
        "infra_faults": infra_faults,
        "cooling_skips": cooling_skips,
        "slot_timeout_skips": slot_timeout_skips,
        "capability_runs": cap_runs,
        "steady_passing_latencies": steady_passing_latencies,
        "warm_latencies": warm_latencies,
        "cold_latencies": cold_latencies,
        "in_tok": in_tok,
        "out_tok": out_tok,
        "rewards": rewards,
    }


def _bucket_upstream_model(bucket_runs: Sequence[Mapping[str, Any]]) -> str | None:
    for run in bucket_runs:
        raw = run.get("upstream_model") or run.get("upstream_model_override")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _top_fault_class(bucket_runs: Sequence[Mapping[str, Any]]) -> str | None:
    for run in reversed(bucket_runs):
        if run.get("fault_owner") != "checker" and (
            fc := str(run.get("fault_class") or "").strip()
        ):
            return fc
    return None


def _aggregate_bucket(bucket_runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compute pass, verdict, latency, token, rate-limit, billing, and reward metrics."""
    count = len(bucket_runs)
    if count == 0:
        return dict(EMPTY_SUMMARY_BUCKET)
    s = _collect_bucket_series(bucket_runs)
    evaluable = max(0, count - s["checker_faults"])
    cap_runs = s["capability_runs"]
    cap_pass = round(s["passed"] / cap_runs, 4) if cap_runs > 0 else None
    last_code, last_err = top_observed_error(bucket_runs)
    steady_pos = s["steady_passing_latencies"]
    med_ms = round(float(statistics.median(steady_pos)), 1) if steady_pos else None
    cw = cold_warm_latency_summary(s["warm_latencies"], s["cold_latencies"])
    return {
        "runs": count,
        "evaluable_runs": evaluable,
        "capability_runs": cap_runs,
        "infra_fault_runs": s["infra_faults"],
        "skipped_cooling_runs": s["cooling_skips"],
        "skipped_slot_timeout_runs": s["slot_timeout_skips"],
        "checker_fault_runs": s["checker_faults"],
        "passed_runs": s["passed"],
        "pass_rate": cap_pass if cap_pass is not None else 0.0,
        "capability_pass_rate": cap_pass,
        "verdict_compliance_rate": round(s["verdict_ok"] / cap_runs, 4) if cap_runs > 0 else 0.0,
        "median_latency_ms": med_ms,
        **cw,
        "avg_input_tokens": round(sum(s["in_tok"]) / count, 1),
        "avg_output_tokens": round(sum(s["out_tok"]) / count, 1),
        "total_input_tokens": sum(s["in_tok"]),
        "total_output_tokens": sum(s["out_tok"]),
        "rate_limit_hits": s["rate_hits"],
        "billing_required_hits": s["billing_hits"],
        "dead_model_hits": s["dead_hits"],
        "transient_error_hits": s["transient_hits"],
        "avg_reward": round(sum(s["rewards"]) / len(s["rewards"]), 4) if s["rewards"] else 0.0,
        "failure_reason": _top_failure_reason(bucket_runs),
        "fault_class": _top_fault_class(bucket_runs),
        "last_http_status": last_code,
        "last_error_reason": last_err,
        "upstream_model": _bucket_upstream_model(bucket_runs),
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


def summarize_sweep_results(
    runs: Sequence[Mapping[str, Any]],
    *,
    panel_provider_diversity: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Aggregate per-run sweep records by slot, case, role, and skill."""
    clean = [run for run in runs if isinstance(run, Mapping)]
    attach_cold_load_overhead(clean)
    by_slot = _group_and_summarize(clean, "slot_id")
    overall = _aggregate_bucket(clean)
    summary = attach_taxonomy_and_cost(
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
                "by_tool": _group_and_summarize(clean, "tool_id"),
                "by_input_format": _group_and_summarize(clean, "input_format_id"),
                "by_output_format": _group_and_summarize(clean, "output_format_id"),
                "catalogs_mutated": False,
            },
            clean,
        ),
        clean,
    )
    skill_lift = summarize_skill_lift_telemetry(
        clean, panel_provider_diversity=panel_provider_diversity
    )
    if skill_lift["profiles"]:
        summary["skill_lift_telemetry"] = skill_lift
    if isinstance(panel_provider_diversity, Mapping):
        summary["panel_provider_diversity"] = dict(panel_provider_diversity)
    return attach_verifier_bias_calibration(summary, clean)


def _as_map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _slot_health(stats: Mapping[str, Any]) -> str:
    if (
        _safe_int(stats.get("billing_required_hits")) > 0
        or str(stats.get("failure_reason") or "").strip() == "billing_required"
    ):
        return "billing_required"
    if slot_quarantine_state(stats)[0]:
        return "quarantined"
    if (
        _safe_int(stats.get("rate_limit_hits")) > 0
        or _safe_int(stats.get("skipped_cooling_runs")) > 0
    ):
        return "rate_limited"
    cap_runs = _safe_int(
        stats.get("capability_runs", stats.get("evaluable_runs", stats.get("runs")))
    )
    if cap_runs == 0:
        return "healthy" if _safe_int(stats.get("infra_fault_runs")) == 0 else "degraded"
    return "degraded" if _safe_float(stats.get("pass_rate")) < UNRELIABLE_PASS_FLOOR else "healthy"


def build_routing_feedback_snapshot(
    summary: Mapping[str, Any], *, now_utc: str | None = None
) -> dict[str, Any]:
    """Convert aggregated per-slot empirical metrics into a redacted routing-feedback snapshot."""
    ts = now_utc.strip() if isinstance(now_utc, str) and now_utc.strip() else ""
    ts = ts or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    slot_outcomes: dict[str, dict[str, Any]] = {}
    usage_models: list[dict[str, Any]] = []
    quarantined_slots: list[str] = []
    totals = [0, 0, 0]
    for slot_id, raw_stats in sorted(_as_map(summary.get("by_slot")).items()):
        if not isinstance(raw_stats, Mapping):
            continue
        quarantined, q_reason = slot_quarantine_state(raw_stats)
        outcome, usage_row, (runs, in_tok, out_tok) = build_slot_feedback_rows(
            str(slot_id),
            raw_stats,
            health=_slot_health(raw_stats),
            quarantined=quarantined,
            quarantine_reason=q_reason,
        )
        if outcome["quarantined"]:
            quarantined_slots.append(str(slot_id))
        totals = [totals[0] + runs, totals[1] + in_tok, totals[2] + out_tok]
        slot_outcomes[str(slot_id)] = outcome
        usage_models.append(usage_row)
    lift = _as_map(summary.get("skill_lift_telemetry"))
    div = lift.get("panel_provider_diversity") or summary.get("panel_provider_diversity")
    payload: dict[str, Any] = {
        "snapshot_at_utc": ts,
        "schema_maturity": "provisional",
        "source": "eval_sweep_digest",
        "slot_outcomes": slot_outcomes,
        "quarantined_slots": sorted(set(quarantined_slots)),
        "observed_usage": observed_usage_block(ts, totals, usage_models),
        "domain_scores": summary.get("domain_scores") or {},
        "pareto_frontier": list(summary.get("pareto_frontier") or []),
        "bias_calibration": summary.get("bias_calibration") or {},
        "skill_lift_profiles": list(lift.get("profiles") or ()),
        "recommended_skill_bindings": list(lift.get("recommended_skill_bindings") or ()),
        "skill_lift_case_flips": list(lift.get("case_flips") or ()),
        "skill_lift_case_regressions": list(lift.get("case_regression_summary") or ()),
        "panel_provider_diversity": dict(div) if isinstance(div, Mapping) else None,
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
    runs, malformed, excluded_variants = parse_trajectory_jsonl_runs(
        target, include_variants=include_variants
    )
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


__all__ = [
    "build_routing_feedback_snapshot",
    "derive_actionable_recommendations",
    "digest_trajectory_jsonl",
    "format_actionable_scoreboard",
    "summarize_sweep_results",
    "write_routing_feedback_json",
]
