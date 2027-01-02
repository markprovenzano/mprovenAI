"""Redacted CLI drain-plan and Morning Brief Markdown formatters."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from adapters.quota_engine.clock_resets import next_window_reset_utc, parse_iso_utc
from adapters.quota_engine.drain.preflight import (
    append_brief_checker_skipped_line,
    append_brief_skipped_unauth_section,
    append_plan_skipped_unauth_lines,
)
from mprovenAI.harness.runtime_policy import redact_payload_values

DEFAULT_MODELS_CATALOG_PATH = Path("catalogs/models.json")


def _str_list(raw: Any) -> list[str]:
    return [str(c) for c in (raw or ()) if str(c).strip()]


def append_brief_discovery_sections(lines: list[str], metrics: Mapping[str, Any]) -> None:
    """Append Discovery Funnel and Newly Graduation-Eligible sections to Morning Brief."""
    ev = _str_list(metrics.get("discovered_candidates_evaluated"))
    ok = _str_list(metrics.get("discovered_candidates_screen_passed"))
    bad = _str_list(metrics.get("discovered_candidates_fast_failed"))
    if ev or ok or bad:
        lines.extend(
            [
                "",
                "## Discovery Funnel Candidates",
                "",
                f"- **Evaluated**: `{len(ev)}` ({', '.join(ev) or 'none'})",
                f"- **Screen Passed**: `{len(ok)}` ({', '.join(ok) or 'none'})",
                f"- **Fast-Failed**: `{len(bad)}` ({', '.join(bad) or 'none'})",
            ]
        )
    grad = [g for g in (metrics.get("graduation_eligible_models") or ()) if isinstance(g, Mapping)]
    if grad:
        lines.extend(["", "## Newly Graduation-Eligible Models (Read-Only Advisory)", ""])
        for g in grad:
            pr, n = float(g.get("pass_rate") or 0.0), int(g.get("sample_count") or 0)
            label = f"{g.get('provider')}:{g.get('upstream_model')}"
            lines.append(f"- `{label}` (pass_rate={pr:.2f}, samples={n})")


def _as_map(raw: Any) -> Mapping[str, Any]:
    return raw if isinstance(raw, Mapping) else {}


def _format_pacing_summary(item: Mapping[str, Any]) -> str:
    layer = str(item.get("pacing_layer") or "").strip()
    cap = item.get("session_budget_cap")
    if not layer and cap is None:
        return ""
    cap_txt = "uncapped" if cap is None else str(cap)
    return f"{layer or 'standard'}(cap={cap_txt})"


def format_drain_plan(summary: Mapping[str, Any]) -> str:
    """Render a concise redacted summary for ``drain --dry-run`` or completed drain runs."""
    redacted = dict(redact_payload_values(dict(summary), redact_pii=True))
    plan = _as_map(redacted.get("budget_plan"))
    eff_stop, wake_m = plan.get("effective_stop_utc"), plan.get("wake_buffer_minutes")
    max_usd = float(plan.get("max_cost_usd") or 0.0)
    ign = bool(plan.get("ignore_proportional_pacing") or redacted.get("ignore_proportional_pacing"))
    lines = [
        "=== Offline / Sleep Window Drain Plan ===",
        f"Session: {redacted.get('session_id', 'preview')} | Mode: {redacted.get('mode', 'mixed')} "
        f"| Status: {redacted.get('status', 'dry_run')}",
        f"Window: {redacted.get('started_at_utc')} -> {redacted.get('ends_at_utc')} "
        f"(effective cutoff: {eff_stop}, wake buffer: {wake_m}m)",
        f"Budget guard: max_cost_usd=${max_usd:.2f} | "
        f"use_post_reset_budget={bool(redacted.get('use_post_reset_budget'))} | "
        f"ignore_proportional_pacing={ign} | interactive_reserve=0% (active)",
        f"Expiring-first cloud wave: {len(plan.get('expiring_first_wave') or [])} model(s) | "
        f"Standard cloud wave: {len(plan.get('standard_cloud_wave') or [])} model(s) | "
        f"Continuous local lanes: {len(plan.get('local_lanes') or [])}",
    ]
    if disc_n := int(plan.get("discovered_candidates_planned") or 0):
        lines.append(f"Discovery funnel candidates queued: {disc_n} untested chat model(s)")
    for label, key in (
        ("Wave 1 (expiring before wake)", "expiring_first_wave"),
        ("Wave 2 (remaining window)", "standard_cloud_wave"),
    ):
        wave = plan.get(key)
        if isinstance(wave, list) and wave:
            lines.append(f"{label}:")
            for i in wave:
                if isinstance(i, Mapping):
                    ptag = f" | pacing={p}" if (p := _format_pacing_summary(i)) else ""
                    lines.append(
                        f"  - {i.get('provider')} | {i.get('upstream_model')} | "
                        f"rem={i.get('remaining_requests')}/{i.get('limit_requests')} | "
                        f"reset={i.get('reset_countdown_local')}{ptag} | lane={i.get('lane_key')}"
                    )
    append_plan_skipped_unauth_lines(lines, plan)
    if report_path := redacted.get("morning_brief_path"):
        lines.append(f"Morning Brief: {report_path}")
    lines.append(f"Catalogs mutated: {bool(redacted.get('catalogs_mutated'))}")
    return "\n".join(lines)


def _brief_wave_table_rows(plan: Mapping[str, Any]) -> list[str]:
    rows: list[str] = []
    for lbl, k in (("expiring_first", "expiring_first_wave"), ("standard", "standard_cloud_wave")):
        rows.extend(
            f"| {lbl} | {i.get('provider')} | {i.get('upstream_model')} | "
            f"{i.get('remaining_requests')}/{i.get('limit_requests')} | "
            f"{i.get('reset_countdown_local')} | {_format_pacing_summary(i) or '-'} | "
            f"{i.get('lane_key')} |"
            for i in (plan.get(k) or [])
            if isinstance(i, Mapping)
        )
    return rows


def format_morning_brief_markdown(summary: Mapping[str, Any]) -> str:
    """Render a redacted Morning Brief Markdown report for ``ledger/drain_reports/``."""
    redacted = dict(redact_payload_values(dict(summary), redact_pii=True))
    plan, metrics = _as_map(redacted.get("budget_plan")), _as_map(redacted.get("metrics"))
    resets = ", ".join(str(r) for r in (metrics.get("resets_crossed") or [])) or "none"
    halted = ", ".join(str(h) for h in (metrics.get("infra_halted_models") or [])) or "none"
    by_prov, by_model = (
        _as_map(metrics.get("calls_by_provider")),
        _as_map(metrics.get("calls_by_model")),
    )
    win_s, win_e = redacted.get("started_at_utc"), redacted.get("ends_at_utc")
    restored = bool(metrics.get("interactive_reserve_restored", True))
    proj = int(metrics.get("warehouse_trials_projected") or 0)
    lines = [
        f"# Morning Brief — Drain Session `{redacted.get('session_id', 'session')}`",
        "",
        f"- **Status**: `{redacted.get('status', 'completed')}` | "
        f"**Mode**: `{redacted.get('mode', 'mixed')}`",
        f"- **Window (UTC)**: `{win_s}` to `{win_e}` "
        f"(wake cutoff: `{plan.get('effective_stop_utc')}`)",
        f"- **Post-Reset Budget Used**: `{bool(redacted.get('use_post_reset_budget'))}` | "
        f"**Interactive Reserve Restored**: `{restored}`",
        f"- **Jobs Completed**: `{int(metrics.get('jobs_completed') or 0)}` | "
        f"**Jobs Skipped (Post-Reset Protected)**: `{int(metrics.get('post_reset_skipped') or 0)}`",
        f"- **Resets Crossed**: `{resets}`",
        f"- **Infra-Halted Models**: `{halted}`",
        f"- **Warehouse Trials Projected**: `{proj}` | "
        f"**Estimated Cost (USD)**: `${float(metrics.get('estimated_cost_usd') or 0.0):.4f}`",
        f"- **Catalogs Mutated**: `{bool(redacted.get('catalogs_mutated'))}`",
    ]
    append_brief_checker_skipped_line(lines, metrics)
    if by_prov or by_model:
        lines.extend(["", "## Calls Consumed", ""])
        lines.extend(f"- Provider `{p}`: `{c}` call(s)" for p, c in sorted(by_prov.items()))
        lines.extend(f"- Model `{m}`: `{c}` call(s)" for m, c in sorted(by_model.items()))
    append_brief_discovery_sections(lines, metrics)
    append_brief_skipped_unauth_section(lines, plan)
    lines.extend(
        [
            "",
            "## Planned Cloud Waves",
            "",
            "| Wave | Provider | Model | Remaining/Limit | Reset (Local) | Pacing | Lane |",
            "| --- | --- | --- | --- | --- | --- | --- |",
            *_brief_wave_table_rows(plan),
            "",
        ]
    )
    return "\n".join(lines)


def write_morning_brief_file(
    session: Mapping[str, Any], *, reports_dir: Path, catalogs_dir: Path | None = None
) -> str:
    """Write a redacted Morning Brief Markdown file strictly outside ``catalogs/``."""
    resolved = reports_dir.resolve()
    protected = (catalogs_dir or Path("catalogs")).resolve()
    if resolved == protected or protected in resolved.parents:
        raise ValueError("drain reports directory must remain outside catalogs/")
    resolved.mkdir(parents=True, exist_ok=True)
    md_file = resolved / f"{session.get('session_id', 'session')}.md"
    md_file.write_text(
        format_morning_brief_markdown({**session, "catalogs_mutated": False}), encoding="utf-8"
    )
    return str(md_file)


def _positive_int(raw: str) -> int:
    val = int(raw)
    if val < 1:
        raise argparse.ArgumentTypeError("value must be a positive integer (>= 1)")
    return val


def add_drain_parser(verbs: Any) -> None:
    """Register the ``drain`` verb on the unified CLI parser."""
    p = verbs.add_parser("drain", help="Plan or execute an offline / sleep window quota drain.")
    p.add_argument("--for", dest="for_duration", default=None, metavar="DURATION")
    p.add_argument("--until", dest="until_clock", default=None, metavar="HH:MM")
    p.add_argument("--mode", choices=["calibrate", "work", "mixed"], default="mixed")
    p.add_argument("--wake-buffer-minutes", type=int, default=None, metavar="N")
    p.add_argument("--max-cost-usd", type=float, default=None, metavar="USD")
    p.add_argument("--secret-backend", default=None, metavar="ADAPTER_ID")
    p.add_argument(
        "--max-parallel-lanes",
        type=_positive_int,
        default=None,
        metavar="N",
        help="Cap concurrent drain worker lanes to a positive integer N.",
    )
    p.add_argument(
        "--no-discovery",
        action="store_true",
        help="Run cataloged slots only, omitting uncataloged discovered candidates.",
    )
    for flag in (
        "--until-reset",
        "--use-post-reset-budget",
        "--ignore-proportional-pacing",
        "--no-prompt",
        "--dry-run",
    ):
        p.add_argument(flag, action="store_true")
    p.add_argument("--json", action="store_true", dest="json_output")


def _ramp_factor(hours: float | None, ramp_hours: float) -> float:
    if ramp_hours <= 0.0 or hours is None or hours >= ramp_hours:
        return 0.0
    return max(0.0, min(1.0, (ramp_hours - hours) / ramp_hours))


def compute_scarcity_signal(  # noqa: PLR0913
    engine: Any,
    quota: Any,
    *,
    stakes: str,
    active_drain_session: Mapping[str, Any] | None,
    current: datetime,
) -> dict[str, Any]:
    """Compute scarcity protection and smooth late-window utilization ramp multiplier."""
    long_p = {"calendar_midnight_tz", "calendar_month_utc"}
    high_s = {"high_stakes", "interactive"}
    all_w = [("account", w) for w in quota.account_windows] + [
        ("model", w) for w in quota.model_windows
    ]
    longs = [(sc, w) for sc, w in all_w if w.reset_policy in long_p and w.limit]
    if not longs:
        return {
            "is_scarce": False,
            "hours_until_reset": None,
            "remaining_ratio": 1.0,
            "scarcity_penalty": 0.0,
            "late_window_boost": 0.0,
            "effective_multiplier": 1.0,
        }
    st, spec = min(longs, key=lambda p: p[1].limit or 10**9)
    row = engine.refresh_window(quota, st, spec, current)
    pol = engine.catalog.scarcity_policy
    limit = int(row.get("limit_value") or spec.limit or 1)
    rem = max(0.0, min(1.0, (limit - int(row.get("used_value") or 0)) / float(max(1, limit))))
    rst = parse_iso_utc(row.get("reset_at_utc")) or next_window_reset_utc(
        spec.reset_policy, now=current, tz_name=spec.timezone or quota.reset_timezone
    )
    hrs = max(0.0, (rst - current).total_seconds() / 3600.0) if rst else None
    is_scarce = limit <= pol.scarce_rpd_ceiling
    sess = active_drain_session or engine.store.get_active_drain_session()
    in_drain = isinstance(sess, Mapping) and str(sess.get("status") or "").lower() == "running"
    ramp = _ramp_factor(hrs, float(pol.utilization_ramp_hours_before_reset))
    boost = round(0.5 * ramp * rem, 4) if rem > 0 else 0.0
    pen = 0.0
    if is_scarce and not in_drain and stakes not in high_s:
        pen = round(0.35 * (1.0 - ramp), 4)
    return {
        "is_scarce": is_scarce,
        "hours_until_reset": round(hrs, 3) if hrs is not None else None,
        "remaining_ratio": round(rem, 4),
        "scarcity_penalty": pen,
        "late_window_boost": boost,
        "effective_multiplier": round(max(0.1, 1.0 - pen + boost), 4),
    }


__all__ = [
    "add_drain_parser",
    "append_brief_discovery_sections",
    "compute_scarcity_signal",
    "format_drain_plan",
    "format_morning_brief_markdown",
    "write_morning_brief_file",
]
