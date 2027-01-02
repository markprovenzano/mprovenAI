"""Deterministic eval sweep scorecard diff generator and PR review summary renderer."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.eval_parts.scoring.baseline import compare_eval_baseline
from adapters.model_check_parts.reviewer_routing import format_participants_markdown
from mprovenAI.harness.runtime_policy import redact_payload_values


def _as_float(val: Any) -> float:
    return float(val) if isinstance(val, int | float) and not isinstance(val, bool) else 0.0


def _slot_deltas(
    candidate_summary: Mapping[str, Any], baseline: Mapping[str, Any]
) -> tuple[list[dict[str, Any]], list[str]]:
    """Compute per-slot pass-rate and latency deltas plus affirmative improvement notes."""
    cand_slots = candidate_summary.get("by_slot")
    base_slots = baseline.get("by_slot")
    if not isinstance(cand_slots, Mapping):
        return [], []
    base_map = base_slots if isinstance(base_slots, Mapping) else {}
    rows: list[dict[str, Any]] = []
    improvements: list[str] = []
    for slot_id, stats in sorted(cand_slots.items()):
        if not isinstance(stats, Mapping):
            continue
        cur_pass = _as_float(stats.get("pass_rate"))
        cur_lat = _as_float(stats.get("median_latency_ms"))
        prev = base_map.get(slot_id)
        prev_pass = _as_float(prev.get("pass_rate")) if isinstance(prev, Mapping) else None
        prev_lat = _as_float(prev.get("median_latency_ms")) if isinstance(prev, Mapping) else None
        pass_delta = round(cur_pass - prev_pass, 4) if prev_pass is not None else None
        lat_delta = round(cur_lat - prev_lat, 1) if prev_lat is not None else None
        rows.append(
            {
                "slot_id": str(slot_id),
                "pass_rate": cur_pass,
                "baseline_pass_rate": prev_pass,
                "pass_rate_delta": pass_delta,
                "median_latency_ms": cur_lat,
                "latency_delta_ms": lat_delta,
            }
        )
        if pass_delta is not None and pass_delta > 0:
            improvements.append(f"{slot_id} pass rate improved by +{pass_delta:.0%}")
    return rows, improvements


def generate_scorecard_diff(
    candidate_report: Mapping[str, Any],
    baseline: Mapping[str, Any] | None,
    *,
    suite_id: str | None = None,
) -> dict[str, Any]:
    """Compare a candidate eval sweep against a saved baseline and flag regressions."""
    bench = candidate_report.get("benchmark")
    cand_bench = bench if isinstance(bench, Mapping) else candidate_report
    summary = candidate_report.get("summary")
    cand_summary = summary if isinstance(summary, Mapping) else {}
    effective_suite = str(
        suite_id or cand_bench.get("suite_id") or (baseline or {}).get("suite_id") or "all"
    )
    cur_pass = _as_float(cand_bench.get("pass_rate", cand_summary.get("overall_pass_rate")))
    cur_lat = _as_float(cand_bench.get("median_latency_ms"))
    cur_ho = cand_bench.get("held_out_pass_rate")
    frontier_raw = cand_summary.get("pareto_frontier")
    frontier = (
        [str(s) for s in frontier_raw]
        if isinstance(frontier_raw, Sequence) and not isinstance(frontier_raw, str | bytes)
        else []
    )
    if not isinstance(baseline, Mapping):
        slot_rows, _ = _slot_deltas(cand_summary, {})
        return dict(
            redact_payload_values(
                {
                    "status": "no_baseline",
                    "suite_id": effective_suite,
                    "candidate_pass_rate": cur_pass,
                    "baseline_pass_rate": None,
                    "pass_rate_delta": None,
                    "candidate_median_latency_ms": cur_lat,
                    "baseline_median_latency_ms": None,
                    "latency_delta_ms": None,
                    "held_out_delta": None,
                    "pareto_frontier": frontier,
                    "slot_deltas": slot_rows,
                    "regressions": [],
                    "improvements": [],
                    "approval_required": True,
                    "catalogs_mutated": False,
                },
                redact_pii=True,
            )
        )

    cmp_res = compare_eval_baseline(cand_bench, baseline)
    base_pass = _as_float(baseline.get("pass_rate"))
    base_lat = _as_float(baseline.get("median_latency_ms"))
    base_ho = baseline.get("held_out_pass_rate")
    ho_delta = (
        round(float(cur_ho) - float(base_ho), 4)
        if isinstance(cur_ho, int | float) and isinstance(base_ho, int | float)
        else None
    )
    slot_rows, improvements = _slot_deltas(cand_summary, baseline)
    if cur_pass > base_pass:
        improvements.insert(0, f"Suite pass rate improved from {base_pass:.0%} to {cur_pass:.0%}")
    regressions = list(cmp_res.get("regressions") or ())
    status = "regressed_hold" if regressions else "ready_for_pr"
    return dict(
        redact_payload_values(
            {
                "status": status,
                "suite_id": effective_suite,
                "candidate_pass_rate": cur_pass,
                "baseline_pass_rate": base_pass,
                "pass_rate_delta": round(cur_pass - base_pass, 4),
                "candidate_median_latency_ms": cur_lat,
                "baseline_median_latency_ms": base_lat,
                "latency_delta_ms": round(cur_lat - base_lat, 1),
                "held_out_delta": ho_delta,
                "pareto_frontier": frontier,
                "slot_deltas": slot_rows,
                "regressions": regressions,
                "improvements": improvements,
                "approval_required": True,
                "catalogs_mutated": False,
            },
            redact_pii=True,
        )
    )


def render_scorecard_pr_body(
    diff_report: Mapping[str, Any],
    *,
    participants: Mapping[str, Any] | None = None,
    summary_note: str = "",
) -> str:
    """Render a compact, redacted pull-request review summary for a scorecard diff."""
    redacted = dict(redact_payload_values(diff_report, redact_pii=True))
    suite = str(redacted.get("suite_id") or "all")
    status = str(redacted.get("status") or "ready_for_pr")
    cur_pass = _as_float(redacted.get("candidate_pass_rate"))
    base_pass = redacted.get("baseline_pass_rate")
    cur_lat = _as_float(redacted.get("candidate_median_latency_ms"))
    base_lat = redacted.get("baseline_median_latency_ms")
    lines = [
        "## Eval Scorecard Diff",
        "",
        f"- Suite: `{suite}` (`{status}`)",
        (
            f"- Pass rate: {cur_pass:.0%} (baseline {float(base_pass):.0%})"
            if isinstance(base_pass, int | float)
            else f"- Pass rate: {cur_pass:.0%} (first baseline)"
        ),
        (
            f"- Median latency: {cur_lat:.0f}ms (baseline {float(base_lat):.0f}ms)"
            if isinstance(base_lat, int | float)
            else f"- Median latency: {cur_lat:.0f}ms"
        ),
    ]
    if frontier := redacted.get("pareto_frontier"):
        lines.append(f"- FinOps Pareto frontier: {', '.join(str(s) for s in frontier)}")
    if summary_note.strip():
        lines.append(f"- Summary: {summary_note.strip()}")
    if improvements := redacted.get("improvements"):
        lines.extend(["", "### Improvements", ""])
        lines.extend(f"- {item}" for item in improvements)
    if regressions := redacted.get("regressions"):
        lines.extend(["", "### Regressions (Hold)", ""])
        lines.extend(f"- {item}" for item in regressions)
    lines.extend(format_participants_markdown(participants))
    lines.extend(
        [
            "",
            "Human merge approval is required ahead of merging into `main` "
            "or activating any catalog promotion.",
        ]
    )
    return "\n".join(lines) + "\n"


__all__ = ["generate_scorecard_diff", "render_scorecard_pr_body"]
