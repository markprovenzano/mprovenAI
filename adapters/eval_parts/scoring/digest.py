"""Eval sweep aggregation, trajectory JSONL digest, and routing-feedback snapshots."""

from __future__ import annotations

import statistics
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.eval_parts.canaries.canary_eval import summarize_skill_lift_telemetry
from adapters.eval_parts.canaries.verifier_bias import attach_verifier_bias_calibration
from adapters.eval_parts.execution.admission_gate import collect_bucket_series
from adapters.eval_parts.execution.runtime_policy import (
    cold_warm_latency_summary,
    write_routing_feedback_json,
)
from adapters.eval_parts.faults.failure_reasons import top_observed_error, top_rate_limit_detail
from adapters.eval_parts.faults.infra_faults import (
    BILLING_FAILURE_REASONS,
    is_neutral_exclusion_metric,
)
from adapters.eval_parts.faults.quarantine import build_slot_feedback_rows, slot_quarantine_state
from adapters.eval_parts.scoring.metrics import attach_cold_load_overhead
from adapters.eval_parts.scoring.pareto import attach_finops_profile
from adapters.eval_parts.scoring.scoreboard import (
    UNRELIABLE_PASS_FLOOR,
    derive_actionable_recommendations,
    format_actionable_scoreboard,
)
from adapters.eval_parts.scoring.taxonomy import (
    attach_taxonomy_and_cost,
    filter_trajectory_runs,
    observed_usage_block,
    parse_trajectory_jsonl_runs,
    run_timestamp_pair,
)
from mprovenAI.harness.runtime_policy import redact_payload_values

EMPTY_SUMMARY_BUCKET: dict[str, Any] = {
    "runs": 0,
    "evaluable_runs": 0,
    "capability_runs": 0,
    "infra_fault_runs": 0,
    "skipped_cooling_runs": 0,
    "skipped_slot_timeout_runs": 0,
    "checker_fault_runs": 0,
    "passed_runs": 0,
    "pass_rate": 0.0,
    "capability_pass_rate": None,
    "verdict_compliance_rate": 0.0,
    "median_latency_ms": 0.0,
    "warm_runs": 0,
    "warm_p50_ms": None,
    "cold_load_runs": 0,
    "cold_load_latency_ms": None,
    "cold_load_p50_ms": None,
    "cold_load_overhead_ms": None,
    "avg_input_tokens": 0.0,
    "avg_output_tokens": 0.0,
    "total_input_tokens": 0,
    "total_output_tokens": 0,
    "rate_limit_hits": 0,
    "billing_required_hits": 0,
    "dead_model_hits": 0,
    "transient_error_hits": 0,
    "avg_reward": 0.0,
    "failure_reason": None,
    "fault_class": None,
    "last_http_status": None,
    "last_error_reason": None,
    "rate_limit_detail": None,
    "last_failure_at_utc": None,
    "last_success_at_utc": None,
    "upstream_model": None,
}


def _safe_float(value: Any) -> float:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def _safe_int(value: Any) -> int:
    return (
        max(0, int(value)) if isinstance(value, int | float) and not isinstance(value, bool) else 0
    )


def _as_map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _bucket_upstream_model(bucket_runs: Sequence[Mapping[str, Any]]) -> str | None:
    return next(
        (
            raw.strip()
            for run in bucket_runs
            if isinstance(
                (raw := run.get("upstream_model") or run.get("upstream_model_override")), str
            )
            and raw.strip()
        ),
        None,
    )


def _top_fault_class(bucket_runs: Sequence[Mapping[str, Any]]) -> str | None:
    return next(
        (
            fc
            for run in reversed(bucket_runs)
            if run.get("fault_owner") != "checker"
            and (fc := str(run.get("fault_class") or "").strip())
        ),
        None,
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


def _slot_run_timestamps(bucket_runs: Sequence[Mapping[str, Any]]) -> tuple[str | None, str | None]:
    last_fail: tuple[float, str] | None = None
    last_ok: tuple[float, str] | None = None
    for run in bucket_runs:
        if run.get("fault_owner") == "checker" or run.get("checker_infra"):
            continue
        ts_pair = run_timestamp_pair(run)
        if ts_pair is None:
            continue
        passed = (
            run.get("benchmark_passed") is not False
            and run.get("screen_passed") is not False
            and str(run.get("status") or "").strip() == "ok"
            and str(run.get("agreement_status") or "").strip() == "agreed"
        )
        if passed:
            if last_ok is None or ts_pair[0] > last_ok[0]:
                last_ok = ts_pair
        elif not is_neutral_exclusion_metric(run) and (
            last_fail is None or ts_pair[0] > last_fail[0]
        ):
            last_fail = ts_pair
    return (last_fail[1] if last_fail else None), (last_ok[1] if last_ok else None)


def _aggregate_bucket(bucket_runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compute pass, verdict, latency, token, rate-limit, billing, and reward metrics."""
    count = len(bucket_runs)
    if count == 0:
        return dict(EMPTY_SUMMARY_BUCKET)
    s = collect_bucket_series(bucket_runs)
    admission_skips = s["cooling_skips"] + s["slot_timeout_skips"] + s["variant_skips"]
    executed = max(0, count - admission_skips)
    evaluable = max(0, executed - s["checker_faults"])
    cap_runs = s["capability_runs"]
    cap_pass = round(s["passed"] / cap_runs, 4) if cap_runs > 0 else None
    last_code, last_err = top_observed_error(bucket_runs)
    last_fail_ts, last_ok_ts = _slot_run_timestamps(bucket_runs)
    passing_pos = s["steady_passing_latencies"] or s["cold_passing_latencies"]
    med_ms = round(float(statistics.median(passing_pos)), 1) if passing_pos else None
    cw = cold_warm_latency_summary(s["warm_latencies"], s["cold_latencies"])
    tok_denom = max(1, len(s["in_tok"]))
    return {
        "runs": executed,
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
        "avg_input_tokens": round(sum(s["in_tok"]) / tok_denom, 1) if s["in_tok"] else 0.0,
        "avg_output_tokens": round(sum(s["out_tok"]) / tok_denom, 1) if s["out_tok"] else 0.0,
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
        "rate_limit_detail": top_rate_limit_detail(bucket_runs),
        "last_failure_at_utc": last_fail_ts,
        "last_success_at_utc": last_ok_ts,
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


def _slot_health(stats: Mapping[str, Any], *, slot_id: str | None = None) -> str:
    if (
        _safe_int(stats.get("billing_required_hits")) > 0
        or str(stats.get("failure_reason") or "").strip() in BILLING_FAILURE_REASONS
    ):
        return "billing_required"
    if slot_quarantine_state(stats, slot_id=slot_id)[0]:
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
        quarantined, q_reason = slot_quarantine_state(raw_stats, slot_id=str(slot_id))
        outcome, usage_row, (runs, in_tok, out_tok) = build_slot_feedback_rows(
            str(slot_id),
            raw_stats,
            health=_slot_health(raw_stats, slot_id=str(slot_id)),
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


def digest_trajectory_jsonl(  # noqa: PLR0913
    log_path: Path | str,
    *,
    include_variants: bool = False,
    since: str | None = None,
    active_only: bool = False,
    catalogs_dir: Path | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Read an existing JSONL trajectory log offline and build scoreboard + routing feedback."""
    started, target = time.monotonic(), Path(log_path)
    if not target.exists():
        raise FileNotFoundError(f"trajectory log path not found: {target}")
    raw_runs, malformed, excluded_variants = parse_trajectory_jsonl_runs(
        target, include_variants=include_variants
    )
    runs, filter_meta = filter_trajectory_runs(
        raw_runs,
        since=since,
        active_only=active_only,
        catalogs_dir=catalogs_dir,
        now_utc=now_utc,
    )
    summary = summarize_sweep_results(runs)
    report: dict[str, Any] = {
        "status": "ok" if runs else "empty",
        "mode": "digest_only",
        "elapsed_ms": max(0, int((time.monotonic() - started) * 1000)),
        "total_runs": len(runs),
        "excluded_variant_runs": excluded_variants,
        "excluded_since_runs": filter_meta["excluded_since_runs"],
        "excluded_inactive_runs": filter_meta["excluded_inactive_runs"],
        "malformed_lines": malformed,
        "runs": runs,
        "summary": summary,
        "routing_feedback": build_routing_feedback_snapshot(summary),
        "recommendations": derive_actionable_recommendations(summary),
        "trajectory_log_path": str(target),
        "feedback_output_path": None,
        "catalogs_mutated": False,
    }
    if filter_meta["since"] or filter_meta["active_only"]:
        report["filters"] = filter_meta
    return dict(redact_payload_values(report, redact_pii=True))


__all__ = [
    "EMPTY_SUMMARY_BUCKET",
    "build_routing_feedback_snapshot",
    "derive_actionable_recommendations",
    "digest_trajectory_jsonl",
    "format_actionable_scoreboard",
    "summarize_sweep_results",
    "write_routing_feedback_json",
]
