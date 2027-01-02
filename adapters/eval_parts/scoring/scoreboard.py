"""Actionable recommendations and concise terminal scoreboard rendering."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.budget import format_budget_summary_lines
from adapters.contract_parts.lineage import load_roster_hygiene_floors
from adapters.eval_parts.canaries.silent_drift import format_silent_drift_lines
from adapters.eval_parts.canaries.skill_lift import format_skill_lift_table_lines
from adapters.eval_parts.canaries.verifier_bias import format_verifier_bias_lines
from adapters.eval_parts.execution.runtime_policy import (
    EvalRuntimePolicy,
    load_eval_runtime_policy,
)
from adapters.eval_parts.faults.failure_reasons import (
    fault_and_quarantine_findings,
    format_issue_detail,
    format_scoreboard_issue,
    format_slot_with_model,
)
from adapters.eval_parts.scheduling.exploration_pools import (
    format_digest_filter_line,
    format_duplicate_alias_line,
    format_exploration_line,
)
from adapters.eval_parts.scheduling.targeting import format_targeting_and_vram_lines
from adapters.eval_parts.scoring.pareto import disagreement_lines, format_pareto_line
from adapters.quota import format_quota_governor_lines
from mprovenAI.harness.runtime_policy import redact_payload_values

_HYGIENE_FLOORS = load_roster_hygiene_floors()

FAST_LATENCY_MS = 2500.0

RELIABLE_PASS_RATE = float(_HYGIENE_FLOORS["high_pass_keep_floor"])

VERDICT_COMPLIANCE_FLOOR = float(_HYGIENE_FLOORS["high_pass_keep_floor"])

UNRELIABLE_PASS_FLOOR = float(_HYGIENE_FLOORS["weak_pass_rate_ceiling"])

TOKEN_BLOAT_AVG_TOKENS = 600.0

MIN_RECOMMENDATIONS = 3

MAX_RECOMMENDATIONS = 6


def _num_float(v: Any) -> float:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else 0.0


def _num_int(v: Any) -> int:
    return max(0, int(v)) if isinstance(v, int | float) and not isinstance(v, bool) else 0


def _pos_float_or_none(v: Any) -> float | None:
    return (
        float(v)
        if isinstance(v, int | float) and not isinstance(v, bool) and float(v) > 0
        else None
    )


def _promotion_finding(
    slot_id: str,
    stats: Mapping[str, Any],
    *,
    evaluable: int,
    blocked_signal: bool,
    policy: EvalRuntimePolicy | None = None,
) -> str | None:
    pol = policy or load_eval_runtime_policy()
    pass_rate = _num_float(stats.get("pass_rate"))
    verdict_rate = _num_float(stats.get("verdict_compliance_rate"))
    med_ms = _pos_float_or_none(stats.get("median_latency_ms"))
    total_runs = max(evaluable, _num_int(stats.get("runs")))
    infra_rate = (
        (_num_int(stats.get("infra_fault_runs")) / float(total_runs)) if total_runs else 0.0
    )
    if (
        evaluable < pol.min_samples_for_fast_reliable
        or blocked_signal
        or med_ms is None
        or pass_rate < RELIABLE_PASS_RATE
        or verdict_rate < VERDICT_COMPLIANCE_FLOOR
        or infra_rate > pol.max_infra_fault_rate_for_fast_reliable
    ):
        return None
    tag = "[FAST+RELIABLE]" if med_ms <= FAST_LATENCY_MS else "[PROMOTE_CANDIDATE]"
    return (
        f"{tag} {slot_id}: {pass_rate:.0%} pass, {verdict_rate:.0%} verdict, "
        f"{med_ms:.0f}ms median; ready for primary routing weight."
    )


def _capability_run_count(stats: Mapping[str, Any]) -> int:
    if "capability_runs" in stats:
        return _num_int(stats.get("capability_runs"))
    return _num_int(stats.get("evaluable_runs", stats.get("runs", 1)))


def _rate_limit_finding_detail(stats: Mapping[str, Any], last_err: str) -> str:
    """Resolve rate-limit-specific parenthetical detail without unrelated failure labels."""
    if explicit := str(stats.get("rate_limit_detail") or "").strip():
        return explicit
    parts: list[str] = []
    raw_ra = stats.get("retry_after_seconds")
    if isinstance(raw_ra, int) and not isinstance(raw_ra, bool) and raw_ra >= 0:
        parts.append(f"retry_after={raw_ra}s")
    if qsrc := str(stats.get("quota_source") or "").strip():
        parts.append(f"quota_source={qsrc}")
    if parts:
        return f"rate_limit_exceeded; {', '.join(parts)}"
    low = last_err.lower()
    if last_err and any(
        tok in low
        for tok in (
            "429",
            "rate_limit",
            "rate limit",
            "too many requests",
            "quota_source=",
            "retry_after=",
        )
    ):
        return last_err
    return "rate_limit_exceeded"


def _slot_findings(slot_id: str, stats: Mapping[str, Any]) -> list[str]:
    """Generate affirmative tagged finding lines for one evaluated model slot."""
    pass_rate = _num_float(stats.get("pass_rate"))
    verdict_rate = _num_float(stats.get("verdict_compliance_rate"))
    avg_out = _num_float(stats.get("avg_output_tokens"))
    rate_hits = _num_int(stats.get("rate_limit_hits"))
    cooling_skips = _num_int(stats.get("skipped_cooling_runs"))
    slot_timeout_skips = _num_int(stats.get("skipped_slot_timeout_runs"))
    reason = str(stats.get("failure_reason") or "mixed outcomes").strip()
    fault_class = str(stats.get("fault_class") or "").strip().upper()
    last_err = str(stats.get("last_error_reason") or "").strip()
    findings, is_billing = fault_and_quarantine_findings(
        slot_id, stats, reason=reason, fault_class=fault_class, last_err=last_err
    )
    cap_runs = _capability_run_count(stats)
    if rate_hits > 0:
        rl_detail = _rate_limit_finding_detail(stats, last_err)
        findings.append(
            f"[RATE_LIMITED] {slot_id}: recorded {rate_hits} rate-limit hit(s) ({rl_detail}); "
            "spread traffic across alternate ready slots or lower concurrency."
        )
    elif cooling_skips > 0:
        findings.append(
            f"[COOLING_SKIPPED] {slot_id}: skipped {cooling_skips} call(s) while shared pool "
            "cooled; retry once open cooldown clears."
        )
    if slot_timeout_skips > 0:
        findings.append(
            f"[TIMEOUT_COOLING] {slot_id}: skipped {slot_timeout_skips} call(s) during slot "
            "timeout cooldown; retry once slot cooldown clears or raise timeout_seconds."
        )
    if cap_runs > 0 and pass_rate < UNRELIABLE_PASS_FLOOR:
        issue_ctx = format_issue_detail(reason, fault_class, last_err)
        findings.append(
            f"[UNRELIABLE] {slot_id}: pass rate {pass_rate:.0%} ({issue_ctx}); "
            "route primary traffic to higher-pass slots while diagnosing."
        )
    if cap_runs > 0 and verdict_rate < VERDICT_COMPLIANCE_FLOOR:
        findings.append(
            f"[VERDICT_DRIFT] {slot_id}: AuditVerdict compliance {verdict_rate:.0%}; "
            "pair with a stricter checker slot or tighten JSON schema guidance."
        )
    if avg_out >= TOKEN_BLOAT_AVG_TOKENS:
        findings.append(
            f"[TOKEN_BLOAT] {slot_id}: averages {avg_out:.0f} output tokens/run; "
            "apply tighter max_output_tokens or compact-handoff framing."
        )
    if promo := _promotion_finding(
        slot_id, stats, evaluable=cap_runs, blocked_signal=rate_hits > 0 or is_billing
    ):
        findings.append(promo)
    return findings


def _pad_recommendations(deduped: list[str], by_slot: Mapping[str, Any]) -> list[str]:
    """Top up findings to ``MIN_RECOMMENDATIONS`` using the leading slot and next steps."""
    if len(deduped) >= MIN_RECOMMENDATIONS:
        return deduped[:MAX_RECOMMENDATIONS]
    ordered = sorted(
        ((str(sid), st) for sid, st in by_slot.items() if isinstance(st, Mapping)),
        key=lambda pair: (
            -(1 if _capability_run_count(pair[1]) > 0 else 0),
            -_num_float(pair[1].get("pass_rate")),
            _num_float(pair[1].get("median_latency_ms")),
            pair[0],
        ),
    )
    top_id, top_stats = ordered[0]
    top_cap = _capability_run_count(top_stats)
    top_pass = _num_float(top_stats.get("pass_rate"))
    top_med = _pos_float_or_none(top_stats.get("median_latency_ms"))
    if top_cap > 0 and top_pass > 0.0 and top_med is not None:
        lead = f"[PROMOTE_CANDIDATE] {top_id}: leads sweep at {top_pass:.0%} pass, {top_med:.0f}ms."
    else:
        lead = f"[EXPAND_SAMPLES] {top_id}: awaiting passing trials (n={top_cap}) before promotion."
    extras = [
        lead,
        "[EXPAND_SAMPLES] Increase --passes (for example --passes 3) and add "
        "--rotate-checker to widen empirical confidence before promoting slots.",
        "[CAPTURE_FEEDBACK] Export --feedback-out outside catalogs/ to feed observed "
        "pass rates and usage totals into future auto-probe routing.",
        "[CHECK_HEALTH] Run python -m adapters.cli doctor --quota to inspect open quota windows.",
    ]
    for line in extras:
        if line not in deduped:
            deduped.append(line)
        if len(deduped) >= MIN_RECOMMENDATIONS:
            break
    return deduped[:MAX_RECOMMENDATIONS]


def derive_actionable_recommendations(summary: Mapping[str, Any]) -> list[str]:
    """Produce 3 to 6 concise, affirmatively framed actionable findings from ``summary``."""
    by_slot = summary.get("by_slot") if isinstance(summary.get("by_slot"), Mapping) else {}
    if not by_slot:
        return [
            "[UNRELIABLE] Zero evaluated runs found; run python -m adapters.model_check "
            "--doctor to verify ready slots.",
            "[EXPAND_SAMPLES] Run python -m adapters.eval_sweep --passes 2 to gather "
            "multi-pass baseline evidence.",
            "[FAST+RELIABLE] Pass --trajectory-log ledger/trajectories.jsonl and "
            "--feedback-out to capture routing feedback.",
        ]
    findings: list[str] = []
    for slot_id, stats in sorted(by_slot.items()):
        if isinstance(stats, Mapping):
            findings.extend(_slot_findings(str(slot_id), stats))
    return _pad_recommendations(list(dict.fromkeys(findings)), by_slot)


def _render_slot_table(by_slot: Mapping[str, Any]) -> list[str]:
    """Render an aligned compact scoreboard table separating capability trials from infra faults."""
    labels = {
        str(sid): format_slot_with_model(
            str(sid),
            str(st.get("upstream_model") or "").strip() if isinstance(st, Mapping) else None,
        )
        for sid, st in by_slot.items()
    }
    width = max(len("Slot"), *(len(label) for label in labels.values()))
    header = (
        f"{'Slot':<{width}}  {'Cap':>4}  {'Pass':>5}  {'Verd':>5}  "
        f"{'MedMs':>6}  {'OutTok':>6}  {'Infra':>5}  {'429':>3}  {'Reward':>6}  Issue"
    )
    rows = [header, "-" * len(header)]
    for slot_id, stats in sorted(by_slot.items()):
        if not isinstance(stats, Mapping):
            continue
        label = labels[str(slot_id)]
        cap_runs = _capability_run_count(stats)
        infra_runs = _num_int(stats.get("infra_fault_runs"))
        pass_cell = f"{_num_float(stats.get('pass_rate')):>5.0%}" if cap_runs > 0 else f"{'n=0':>5}"
        verd_rate = _num_float(stats.get("verdict_compliance_rate"))
        verd_cell = f"{verd_rate:>5.0%}" if cap_runs > 0 else f"{'-':>5}"
        med_val = _pos_float_or_none(stats.get("median_latency_ms"))
        med_cell = f"{med_val:>6.0f}" if med_val is not None else f"{'-':>6}"
        issue = format_scoreboard_issue(stats)
        out_tok = _num_float(stats.get("avg_output_tokens"))
        rl_hits = _num_int(stats.get("rate_limit_hits"))
        avg_rew = _num_float(stats.get("avg_reward"))
        rows.append(
            f"{label:<{width}}  {f'n={cap_runs}':>4}  {pass_cell}  {verd_cell}  {med_cell}  "
            f"{out_tok:>6.0f}  {infra_runs:>5}  {rl_hits:>3}  {avg_rew:>+6.2f}  {issue}"
        )
    return rows


def _resolve_recommendations(redacted: Mapping[str, Any], summary: Mapping[str, Any]) -> list[str]:
    recs_raw = redacted.get("recommendations")
    if isinstance(recs_raw, Sequence) and not isinstance(recs_raw, str | bytes):
        return [str(item).strip() for item in recs_raw if str(item).strip()]
    return derive_actionable_recommendations(summary)


def _format_benchmark_lines(redacted: Mapping[str, Any]) -> list[str]:
    """Render the compact golden-benchmark summary when a graded suite is present."""
    bench = redacted.get("benchmark")
    if not isinstance(bench, Mapping):
        return []
    suite = str(bench.get("suite_id") or "all")
    lines = [
        f"Golden benchmark {suite}: {_num_float(bench.get('pass_rate')):.0%} pass, "
        f"{_num_float(bench.get('median_latency_ms')):.0f}ms median, "
        f"baseline {bench.get('baseline_status', 'absent')}."
    ]
    ho_runs = _num_int(bench.get("held_out_runs"))
    if ho_runs > 0 and bench.get("held_out_pass_rate") is not None:
        lines.append(
            f"Frozen held_out split ({ho_runs} runs): "
            f"{_num_float(bench.get('held_out_pass_rate')):.0%} pass."
        )
    if path := str(bench.get("baseline_path") or "").strip():
        lines.append(f"Baseline file: {path}")
    if mismatch := str(bench.get("scope_mismatch_note") or "").strip():
        lines.append(f"Baseline scope note: {mismatch}")
    regressions = bench.get("regressions")
    if isinstance(regressions, Sequence) and not isinstance(regressions, str | bytes):
        lines.extend(f"- {item}" for item in list(regressions)[:4])
    return lines


def _format_footer_lines(
    redacted: Mapping[str, Any], summary: Mapping[str, Any], slot_count: int
) -> list[str]:
    elapsed = _num_int(redacted.get("elapsed_ms"))
    total_runs = _num_int(summary.get("total_runs", redacted.get("total_runs")))
    footer = [
        f"Elapsed: {elapsed}ms | Runs: {total_runs} | Slots: {slot_count} | Catalogs mutated: False"
    ]
    if log_path := str(redacted.get("trajectory_log_path") or "").strip():
        footer.append(f"Trajectory log: {log_path}")
    if fb_path := str(redacted.get("feedback_output_path") or "").strip():
        footer.append(f"Routing feedback: {fb_path}")
    footer.append("Run with --json for full redacted sweep report and routing_feedback.")
    return footer


def _as_map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _format_pareto_and_taxonomy_lines(summary: Mapping[str, Any]) -> list[str]:
    frontier = summary.get("pareto_frontier")
    names = (
        [str(i) for i in frontier]
        if isinstance(frontier, Sequence) and not isinstance(frontier, str | bytes)
        else []
    )
    lines = [p] if (p := format_pareto_line(names)) else []
    if taxonomy := _as_map(summary.get("failure_taxonomy")):
        lines.append(
            f"Failure taxonomy: {', '.join(f'{k}={v}' for k, v in list(taxonomy.items())[:5])}"
        )
    return lines


def format_actionable_scoreboard(report: Mapping[str, Any]) -> str:
    """Render one compact, secret/PII-redacted plain-English terminal scoreboard card."""
    redacted = dict(redact_payload_values(report, redact_pii=True))
    summary = _as_map(redacted.get("summary"))
    by_slot = _as_map(summary.get("by_slot"))
    recs = _resolve_recommendations(redacted, summary)
    lines = ["=== mprovenAI Eval Sweep Scoreboard ==="]
    if flt_line := format_digest_filter_line(redacted):
        lines.append(flt_line)
    if by_slot:
        lines.extend(_render_slot_table(by_slot))
    else:
        lines.append("Evaluated slots: none (verify ready slots with --doctor).")
    lines.extend(format_skill_lift_table_lines(summary))
    for label, key in (
        ("Roles evaluated", "by_role"),
        ("Skills evaluated", "by_skill"),
        ("Tools evaluated", "by_tool"),
        ("Input formats evaluated", "by_input_format"),
        ("Output formats evaluated", "by_output_format"),
    ):
        if bucket := _as_map(summary.get(key)):
            lines.append(f"{label}: {', '.join(sorted(map(str, bucket)))}")
    lines.extend(_format_benchmark_lines(redacted))
    lines.extend(format_silent_drift_lines(_as_map(redacted.get("benchmark"))))
    lines.extend(format_verifier_bias_lines(summary))
    raw_runs = redacted.get("runs")
    if review := disagreement_lines(raw_runs if isinstance(raw_runs, list) else []):
        lines.extend(["Case review:", *review])
    for fn in (format_duplicate_alias_line, format_exploration_line):
        if line := fn(redacted):
            lines.append(line)
    lines.extend(format_targeting_and_vram_lines(redacted, by_slot))
    lines.extend(_format_pareto_and_taxonomy_lines(summary))
    lines.extend(["Actionable Findings:", *(f"- {item}" for item in recs[:MAX_RECOMMENDATIONS])])
    lines.extend(format_budget_summary_lines(redacted.get("budget_guardrails")))
    lines.extend(format_quota_governor_lines(redacted.get("quota_governor")))
    lines.extend(_format_footer_lines(redacted, summary, len(by_slot)))
    return "\n".join(lines)


__all__ = [
    "FAST_LATENCY_MS",
    "MAX_RECOMMENDATIONS",
    "MIN_RECOMMENDATIONS",
    "RELIABLE_PASS_RATE",
    "TOKEN_BLOAT_AVG_TOKENS",
    "UNRELIABLE_PASS_FLOOR",
    "VERDICT_COMPLIANCE_FLOOR",
    "derive_actionable_recommendations",
    "format_actionable_scoreboard",
]
