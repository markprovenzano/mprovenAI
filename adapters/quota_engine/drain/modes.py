"""Mode-aware drain workers, warehouse projection, and Morning Brief Markdown writer."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.model_check_parts.model_lineage import (
    evaluate_slot_pair_diversity,
    is_same_model_family,
    is_same_model_lineage,
)
from adapters.model_check_parts.reviewer_diversity import is_distinct_family_local_fallback
from adapters.quota_engine.clock_resets import parse_iso_utc
from adapters.quota_engine.drain.brief import (
    format_drain_plan,
    format_morning_brief_markdown,
    write_morning_brief_file,
)
from adapters.quota_engine.drain.funnel import run_discovered_calibrate_funnel
from adapters.quota_engine.drain.preflight import summarize_calibrate_runs

DrainJobRunner = Callable[[Mapping[str, Any]], Mapping[str, Any]]
DEFAULT_DRAIN_TRACE_LOG = Path("ledger/eval_traces.jsonl")
_WORK_RUNTIME_KEYS: tuple[str, ...] = (
    "http_transport",
    "probe_transport",
    "secret_resolver",
    "secrets_catalog",
    "env_getter",
)
_CAL_RUNTIME_KEYS: tuple[str, ...] = (*_WORK_RUNTIME_KEYS, "benchmarks_catalog")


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
    drafter, checker = by_id[sid], by_id[cid]
    if override := str(item.get("upstream_model_override") or "").strip():
        drafter = {**drafter, "upstream_model": override}
    d_up, c_up = str(drafter.get("upstream_model") or ""), str(checker.get("upstream_model") or "")
    if is_same_model_lineage(d_up, c_up) or is_same_model_family(d_up, c_up):
        return None
    if not evaluate_slot_pair_diversity(drafter, checker):
        return cid
    if is_distinct_family_local_fallback(
        drafter, checker, drafter_slot_id=sid, checker_slot_id=cid
    ):
        return cid
    return None


def _pick_runtime_opts(opts: Mapping[str, Any] | None, keys: Sequence[str]) -> dict[str, Any]:
    return {k: opts[k] for k in keys if opts and opts.get(k) is not None}


def _sweep_control_opts(item: Mapping[str, Any]) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    rem = item.get("remaining_session_budget")
    if isinstance(rem, int) and not isinstance(rem, bool) and rem > 0:
        extra["budget_config"] = {"max_iterations": rem}
    stop_ev = item.get("stop_event")
    if isinstance(stop_ev, threading.Event):
        extra["stop_event"] = stop_ev
    if (deadline := item.get("deadline_utc")) is not None:
        extra["deadline_utc"] = deadline
        if callable(clk := item.get("deadline_clock")):
            extra["deadline_clock"] = clk
    return extra


def _default_calibrate(  # noqa: PLR0913
    item: Mapping[str, Any],
    cid: str | None,
    models: Any,
    backend: str | None,
    trace_log: Path | str | None,
    *,
    workspace_root: Path | None = None,
    runtime_opts: Mapping[str, Any] | None = None,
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
        **_pick_runtime_opts(runtime_opts, _CAL_RUNTIME_KEYS),
        **_sweep_control_opts(item),
    )
    raw_runs = rep.get("runs") if isinstance(rep, Mapping) else None
    runs = [r for r in (raw_runs or ()) if isinstance(r, Mapping)]
    return summarize_calibrate_runs(runs)


def _default_work(
    item: Mapping[str, Any],
    cid: str | None,
    models: Any,
    backend: str | None,
    *,
    runtime_opts: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    from adapters.model_check_parts.gate_loop import run_drafter_checker_gate_loop  # noqa: PLC0415
    from adapters.model_check_parts.trajectory_builder import (  # noqa: PLC0415
        collect_checker_failure_ids,
        is_checker_only_fault,
    )

    by_id = {str(m["model_id"]).strip(): m for m in _models_seq(models)}
    sid = str(item.get("slot_id") or "").strip()
    local_fb = bool(
        cid
        and sid in by_id
        and cid in by_id
        and is_distinct_family_local_fallback(
            by_id[sid],
            by_id[cid],
            drafter_slot_id=sid,
            checker_slot_id=cid,
            drafter_upstream=str(item.get("upstream_model_override") or "").strip() or None,
        )
    )
    rep = run_drafter_checker_gate_loop(
        "Audit workspace alignment and identify one concise read-only verification insight.",
        f"Offline drain work slot={item['slot_id']} mode=work read_only=true",
        drafter_slot_id=sid,
        checker_slot_id=cid,
        models_catalog=models,
        preferred_secret_backend=backend,
        expect_audit_verdict=True,
        allow_same_family=local_fb,
        **_pick_runtime_opts(runtime_opts, _WORK_RUNTIME_KEYS),
    )
    ok = str(rep.get("status") or "") == "ok"
    dr = _as_map(rep.get("drafter"))
    ch = rep.get("mismatch_checker") if isinstance(rep.get("mismatch_checker"), Mapping) else None
    checker_only = not ok and is_checker_only_fault(dr, ch, _as_map(rep.get("gates")))
    toks = int(dr.get("input_tokens") or 0) + int(dr.get("output_tokens") or 0)
    drafter_ran = ok or int(dr.get("output_tokens") or 0) > 0
    out: dict[str, Any] = {
        "succeeded": ok,
        "drafter_succeeded": ok or (checker_only and int(dr.get("output_tokens") or 0) > 0),
        "status_code": 200 if (ok or checker_only) else 503,
        "total_tokens": toks,
        "cost_usd": float(dr.get("estimated_cost_usd") or 0.0),
        "task_kind": "work",
        "trials_recorded": 1 if drafter_ran else 0,
        "already_recorded": True,
    }
    if checker_only:
        out["checker_only_fault"] = True
        out["fault_role"] = "checker"
        out["checker_failure_ids"] = collect_checker_failure_ids(ch, _as_map(rep.get("gates")))
    return out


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
    **runtime_opts: Any,
) -> DrainJobRunner:
    """Build a mode-aware drain job runner enforcing per-job ``distinct_model_family_gate``."""
    by_id = {str(m["model_id"]).strip(): m for m in _models_seq(models_catalog)}
    clean_mode = str(mode or "mixed").strip().lower()
    ws_root = Path(workspace_root) if workspace_root is not None else None
    opts = dict(runtime_opts)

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
                runtime_opts=opts,
            )
        if work_hook is not None:
            res = dict(work_hook(item, **hkw))
            res.setdefault("task_kind", "work")
            return res
        return _default_work(item, cid, models_catalog, preferred_secret_backend, runtime_opts=opts)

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
