"""Mode-aware drain workers, warehouse projection, and Morning Brief Markdown writer."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.model_check_parts.model_lineage import evaluate_slot_pair_diversity
from adapters.quota_engine.clock_resets import parse_iso_utc
from adapters.quota_engine.drain.funnel import (
    append_brief_discovery_sections,
    run_discovered_calibrate_funnel,
)
from mprovenAI.harness.runtime_policy import redact_payload_values

DrainJobRunner = Callable[[Mapping[str, Any]], Mapping[str, Any]]
DEFAULT_DRAIN_TRACE_LOG = Path("ledger/eval_traces.jsonl")


def is_drain_session_active(session: Mapping[str, Any] | None, current: datetime) -> bool:
    """Return True while ``session`` is running ahead of its wake-buffer cutoff."""
    if not isinstance(session, Mapping) or str(session.get("status") or "").lower() != "running":
        return False
    ends = parse_iso_utc(str(session.get("ends_at_utc") or ""))
    buf = max(0, int(session.get("wake_buffer_seconds") or 0))
    return ends is None or current < (ends - timedelta(seconds=buf))


def _as_map(raw: Any) -> Mapping[str, Any]:
    return raw if isinstance(raw, Mapping) else {}


def _models_seq(
    raw: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> list[Mapping[str, Any]]:
    items = raw.get("models", []) if isinstance(raw, Mapping) else raw
    if not isinstance(items, Sequence) or isinstance(items, str | bytes):
        return []
    return [m for m in items if isinstance(m, Mapping) and str(m.get("model_id") or "").strip()]


def select_eligible_drain_models(
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None, max_cost: float
) -> list[Mapping[str, Any]]:
    """Filter non-paused concrete/meta-router catalog models honoring ``max_cost_usd``."""
    out: list[Mapping[str, Any]] = []
    for m in _models_seq(models_catalog):
        if str(m.get("status") or "").strip().lower() == "paused":
            continue
        if str(m.get("slot_kind") or "").strip().lower() == "template":
            continue
        upstream = m.get("upstream_model")
        if not isinstance(upstream, str) or not upstream.strip():
            continue
        top = max(float(m.get("cost_per_1m_input") or 0), float(m.get("cost_per_1m_output") or 0))
        if max_cost > 0.0 or top <= 0.0:
            out.append(m)
    return out


def _verified_checker(
    item: Mapping[str, Any], by_id: Mapping[str, Mapping[str, Any]]
) -> str | None:
    sid, cid = (
        str(item.get("slot_id") or "").strip(),
        str(item.get("checker_slot_id") or "").strip() or None,
    )
    if not cid or sid not in by_id or cid not in by_id:
        return cid
    drafter = by_id[sid]
    override = str(item.get("upstream_model_override") or "").strip()
    if override:
        drafter = {**drafter, "upstream_model": override}
    return None if evaluate_slot_pair_diversity(drafter, by_id[cid]) else cid


def _default_calibrate(  # noqa: PLR0913
    item: Mapping[str, Any],
    cid: str | None,
    models: Any,
    backend: str | None,
    trace_log: Path | str | None,
    *,
    workspace_root: Path | None = None,
) -> dict[str, Any]:
    if isinstance(raw := item.get("is_discovered_candidate"), bool) and raw:
        return run_discovered_calibrate_funnel(
            item,
            cid,
            models,
            backend,
            trace_log,
            default_trace_log=DEFAULT_DRAIN_TRACE_LOG,
            workspace_root=workspace_root,
        )
    from adapters.eval_sweep import run_eval_sweep  # noqa: PLC0415

    rep = run_eval_sweep(
        explicit_slots=[str(item["slot_id"])],
        checker_slot_id=cid,
        passes=1,
        max_cases=1,
        max_concurrency=1,
        benchmark=True,
        split="all",
        include_roles=True,
        include_skills=True,
        include_formats=True,
        include_reviewer_canaries=True,
        targeting="coverage",
        preferred_secret_backend=backend,
        trajectory_log_path=trace_log or DEFAULT_DRAIN_TRACE_LOG,
        models_catalog=models,
    )
    raw_runs = rep.get("runs") if isinstance(rep, Mapping) else None
    runs = [r for r in (raw_runs or ()) if isinstance(r, Mapping)]
    ok = any(r.get("status") == "ok" for r in runs)
    return {
        "succeeded": ok,
        "status_code": 200 if ok else 503,
        "total_tokens": sum(int(r.get("total_tokens") or 0) for r in runs),
        "cost_usd": sum(float(r.get("estimated_cost_usd") or 0.0) for r in runs),
        "task_kind": "calibrate",
        "trials_recorded": len(runs),
        "already_recorded": True,
    }


def _default_work(
    item: Mapping[str, Any], cid: str | None, models: Any, backend: str | None
) -> dict[str, Any]:
    from adapters.model_check_parts.gate_loop import run_drafter_checker_gate_loop  # noqa: PLC0415

    rep = run_drafter_checker_gate_loop(
        "Audit workspace alignment and identify one concise read-only verification insight.",
        f"Offline drain work slot={item['slot_id']} mode=work read_only=true",
        drafter_slot_id=str(item["slot_id"]),
        checker_slot_id=cid,
        models_catalog=models,
        preferred_secret_backend=backend,
        expect_audit_verdict=True,
    )
    ok = str(rep.get("status") or "") == "ok"
    raw_dr = rep.get("drafter")
    dr: Mapping[str, Any] = raw_dr if isinstance(raw_dr, Mapping) else {}
    toks = int(dr.get("input_tokens") or 0) + int(dr.get("output_tokens") or 0)
    return {
        "succeeded": ok,
        "status_code": 200 if ok else 503,
        "total_tokens": toks,
        "cost_usd": float(dr.get("estimated_cost_usd") or 0.0),
        "task_kind": "work",
        "already_recorded": True,
    }


def build_default_drain_job_runner(  # noqa: PLR0913
    *,
    mode: str = "mixed",
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    preferred_secret_backend: str | None = None,
    no_prompt: bool = False,
    trajectory_log_path: Path | str | None = None,
    workspace_root: Path | str | None = None,
    eval_hook: Callable[..., Mapping[str, Any]] | None = None,
    work_hook: Callable[..., Mapping[str, Any]] | None = None,
) -> DrainJobRunner:
    """Build a mode-aware drain job runner enforcing per-job ``distinct_model_family_gate``."""
    by_id = {str(m["model_id"]).strip(): m for m in _models_seq(models_catalog)}
    clean_mode = str(mode or "mixed").strip().lower()
    ws_root = Path(workspace_root) if workspace_root is not None else None

    def _run(item: Mapping[str, Any]) -> Mapping[str, Any]:
        cid = _verified_checker(item, by_id)
        is_cal = clean_mode == "calibrate" or (
            clean_mode == "mixed" and str(item.get("wave") or "") == "expiring_first"
        )
        hkw = {
            "checker_slot_id": cid,
            "preferred_secret_backend": preferred_secret_backend,
            "no_prompt": no_prompt,
        }
        if is_cal:
            if eval_hook is not None:
                res = dict(eval_hook(item, **hkw))
                res.setdefault("task_kind", "calibrate")
                res.setdefault("trials_recorded", 1 if res.get("succeeded", True) else 0)
                return res
            return _default_calibrate(
                item,
                cid,
                models_catalog,
                preferred_secret_backend,
                trajectory_log_path,
                workspace_root=ws_root,
            )
        if work_hook is not None:
            res = dict(work_hook(item, **hkw))
            res.setdefault("task_kind", "work")
            return res
        return _default_work(item, cid, models_catalog, preferred_secret_backend)

    return _run


def project_drain_warehouse(
    *,
    trajectory_log_path: Path | str | None = None,
    warehouse_projector: Callable[[], Mapping[str, Any]] | None = None,
) -> int:
    """Trigger read-only ``eval_warehouse.sqlite`` projection cleanly at drain end."""
    if warehouse_projector is not None:
        res = warehouse_projector()
        return int(res.get("rows_ingested") or res.get("rows_read") or 0)
    source = Path(trajectory_log_path or DEFAULT_DRAIN_TRACE_LOG)
    if not source.is_file():
        return 0
    from adapters.analytics_parts.project import project_eval_analytics  # noqa: PLC0415

    res = project_eval_analytics(trajectory_input=source)
    return int(res.get("rows_ingested") or res.get("rows_read") or 0)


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
    plan = _as_map(redacted.get("budget_plan"))
    metrics = _as_map(redacted.get("metrics"))
    resets = ", ".join(str(r) for r in (metrics.get("resets_crossed") or [])) or "none"
    halted = ", ".join(str(h) for h in (metrics.get("infra_halted_models") or [])) or "none"
    by_prov = _as_map(metrics.get("calls_by_provider"))
    by_model = _as_map(metrics.get("calls_by_model"))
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
    if by_prov or by_model:
        lines.extend(["", "## Calls Consumed", ""])
        lines.extend(f"- Provider `{p}`: `{c}` call(s)" for p, c in sorted(by_prov.items()))
        lines.extend(f"- Model `{m}`: `{c}` call(s)" for m, c in sorted(by_model.items()))
    append_brief_discovery_sections(lines, metrics)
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


__all__ = [
    "DEFAULT_DRAIN_TRACE_LOG",
    "DrainJobRunner",
    "build_default_drain_job_runner",
    "format_drain_plan",
    "format_morning_brief_markdown",
    "is_drain_session_active",
    "project_drain_warehouse",
    "select_eligible_drain_models",
    "write_morning_brief_file",
]
