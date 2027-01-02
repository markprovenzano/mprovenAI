"""Post-run eval sweep report finalization with version provenance and cooldown metadata."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.budget import CycleBudgetTracker
from adapters.eval_parts.execution.job_guards import sync_degraded_cooldowns_from_runs
from adapters.eval_parts.execution.runtime_policy import (
    append_sweep_halt_trace,
    write_routing_feedback_json,
)
from adapters.eval_parts.faults.quarantine import (
    exclude_quarantined_defaults,
    quarantined_slot_ids_from_feedback,
)
from adapters.eval_parts.scheduling import exploration as _exp
from adapters.eval_parts.scheduling import variants as _variants
from adapters.eval_parts.scheduling.cases import (
    clean_slots,
    filter_scoped_slots,
    schedule_sweep_jobs,
)
from adapters.eval_parts.scheduling.local_schedule import resolved_backends
from adapters.eval_parts.scheduling.targeting import apply_coverage_targeting_to_jobs
from adapters.eval_parts.scoring.baseline import build_benchmark_summary
from adapters.eval_parts.scoring.digest import (
    build_routing_feedback_snapshot,
    derive_actionable_recommendations,
    summarize_sweep_results,
)
from adapters.eval_parts.scoring.version_provenance import build_baseline_version_fingerprint
from adapters.onboarding_parts.local_roster_stats import resolve_warehouse_path
from adapters.onboarding_parts.watchlist_sync import sync_and_probe_sweep_watchlist
from adapters.quota import attach_quota_status
from adapters.quota_parts.compute_cloud_signals import warehouse_signals
from mprovenAI.harness.runtime_policy import redact_payload_values


def sweep_report_status(tracker: CycleBudgetTracker, runs: Sequence[Mapping[str, Any]]) -> str:
    """Resolve top-level eval sweep report status accounting for budget halts."""
    if tracker.halted:
        return "halted"
    return "ok" if runs else "needs_setup"


def assemble_eval_sweep_report(  # noqa: PLR0913
    *,
    tracker: CycleBudgetTracker,
    discovery: Mapping[str, Any],
    cases: Sequence[Mapping[str, Any]],
    runs: Sequence[Mapping[str, Any]],
    summary: Mapping[str, Any],
    selected_labels: Sequence[str],
    combined_variants: Sequence[tuple[str, str]],
    routing_feedback: Mapping[str, Any],
    all_recs: Sequence[str],
    explore_recs: Sequence[str],
    exploration_plan: Mapping[str, Any] | None,
    benchmark_summary: Mapping[str, Any] | None,
    passes: int,
    max_concurrency: int,
    elapsed_ms: int,
    safe_log: str | None,
) -> dict[str, Any]:
    """Assemble the standard eval_sweep report dictionary."""
    report: dict[str, Any] = {
        "status": sweep_report_status(tracker, runs),
        "halted": tracker.halted,
        "halt_reason": tracker.halt_reason,
        "budget_guardrails": tracker.snapshot(),
        "mode": "eval_sweep",
        "scope": discovery["scope"],
        "passes": int(passes),
        "max_concurrency": int(max_concurrency),
        "elapsed_ms": max(0, int(elapsed_ms)),
        "selected_slots": list(selected_labels),
        "variants": [f"{s}={u}" for s, u in combined_variants],
        "paused_slots": discovery["paused_slots"],
        "quarantined_slots": discovery.get("quarantined_slots", []),
        "skipped_slots": discovery["skipped_slots"],
        "skipped_duplicate_aliases": discovery.get("skipped_duplicate_aliases", []),
        "case_ids": [str(case["case_id"]) for case in cases],
        "total_runs": len(runs),
        "runs": list(runs),
        "summary": dict(summary),
        "routing_feedback": dict(routing_feedback),
        "recommendations": list(all_recs),
        "trajectory_log_path": safe_log,
        "feedback_output_path": None,
        "catalogs_mutated": False,
    }
    if exploration_plan is not None:
        report["exploration"] = {
            **exploration_plan,
            "onboarding_recommendations": list(explore_recs),
        }
    if benchmark_summary is not None:
        report["benchmark"] = dict(benchmark_summary)
    return report


def attach_sweep_postrun_metadata(
    report: dict[str, Any],
    *,
    ctx: Mapping[str, Any],
    cooldowns_recorded: Sequence[Mapping[str, Any]],
    version_provenance: Mapping[str, Any],
) -> dict[str, Any]:
    """Attach version provenance, short-circuit, and cooldown metadata onto ``report``."""
    report["version_provenance"] = dict(version_provenance)
    if short_circuited := ctx.get("short_circuited_slots"):
        report["short_circuited_slots"] = dict(short_circuited)
    if cooldowns_recorded:
        report["degraded_cooldowns_recorded"] = list(cooldowns_recorded)
    if isinstance((targeting := ctx.get("targeting_summary")), Mapping):
        report["targeting"] = dict(targeting)
    return report


def finalize_sweep_report(  # noqa: PLR0913
    *,
    runs: Sequence[Mapping[str, Any]],
    ctx: Mapping[str, Any],
    discovery: Mapping[str, Any],
    cases: Sequence[Mapping[str, Any]],
    loaded_models: Any,
    explore_state_path: Path | str | None,
    panel_div: Mapping[str, Any],
    exp_plan: Mapping[str, Any] | None,
    all_variants: Sequence[tuple[str, str]],
    benchmark: bool,
    dataset_rev: str,
    active_tracker: Any,
    passes: int,
    max_concurrency: int,
    elapsed_ms: int,
    safe_log: str | None,
) -> dict[str, Any]:
    """Summarize runs, attach version provenance, cooldowns, and quota status onto final report."""
    cooldowns = sync_degraded_cooldowns_from_runs(
        runs, models_catalog=loaded_models, explore_state_path=explore_state_path
    )
    watchlist_sync, watchlist_probes = sync_and_probe_sweep_watchlist(
        runs, loaded_models=loaded_models, ctx=ctx, discovery=discovery
    )
    summary = _variants.attach_slot_upstream_models(
        summarize_sweep_results(runs, panel_provider_diversity=panel_div),
        discovery.get("slot_upstream_models") or {},
    )
    if watchlist_probes is not None:
        summary["watchlist_probes"] = watchlist_probes
    explore_recs = _exp.build_exploration_recommendations(runs, exp_plan)
    all_recs = list(dict.fromkeys([*explore_recs, *derive_actionable_recommendations(summary)]))
    bench_sum = (
        build_benchmark_summary(
            runs, scope=discovery["scope"], cases=cases, dataset_revision=dataset_rev
        )
        if benchmark
        else None
    )
    report = assemble_eval_sweep_report(
        tracker=active_tracker,
        discovery=discovery,
        cases=cases,
        runs=runs,
        summary=summary,
        selected_labels=_variants.resolve_selected_labels(
            discovery,
            all_variants,
            include_selected=bool(
                (exp_plan is not None and exp_plan.get("enabled"))
                or discovery.get("discovered_local_variants")
            ),
        ),
        combined_variants=all_variants,
        routing_feedback=build_routing_feedback_snapshot(summary),
        all_recs=all_recs,
        explore_recs=explore_recs,
        exploration_plan=exp_plan,
        benchmark_summary=bench_sum,
        passes=passes,
        max_concurrency=max_concurrency,
        elapsed_ms=elapsed_ms,
        safe_log=safe_log,
    )
    attach_sweep_postrun_metadata(
        report,
        ctx=ctx,
        cooldowns_recorded=cooldowns,
        version_provenance=build_baseline_version_fingerprint(
            runs=runs, cases=cases, scope=discovery["scope"], dataset_revision=dataset_rev
        ),
    )
    if watchlist_sync["recorded"] or watchlist_sync["graduated"]:
        report["model_watchlist_updates"] = watchlist_sync
    if watchlist_probes is not None:
        report["watchlist_probes"] = watchlist_probes
    attach_quota_status(report)
    return dict(redact_payload_values(report, redact_pii=True))


def assemble_discovery_from_doctor(  # noqa: PLR0913
    *,
    clean_scope: str,
    doctor: Mapping[str, Any],
    loaded_models: Any,
    explicit_clean: list[str],
    explicit_union: list[str],
    variant_slots: Sequence[str],
    paused_ids: set[str],
    probe_quarantined: bool,
    routing_feedback: Mapping[str, Any] | None,
    routing_feedback_path: Path | str | None,
) -> dict[str, Any]:
    """Filter doctor slots by pause, quarantine, deduplication, and scope."""
    live_fb = _variants.resolve_sweep_feedback(routing_feedback, routing_feedback_path)
    quarantined_ids = quarantined_slot_ids_from_feedback(live_fb)
    ready_local = _variants.exclude_paused_defaults(
        clean_slots(doctor.get("ready_local_slots")), paused_ids, explicit_union
    )
    all_local = exclude_quarantined_defaults(
        ready_local, quarantined_ids, explicit_union, probe_quarantined=probe_quarantined
    )
    resolved_local_models = dict(doctor.get("resolved_local_models") or {})
    resolved_local_endpoints = dict(doctor.get("resolved_local_endpoints") or {})
    skipped_duplicates: list[dict[str, Any]] = []
    if not variant_slots:
        all_local, skipped_duplicates = _variants.deduplicate_local_slots(
            all_local,
            resolved_endpoints=resolved_local_endpoints,
            resolved_models=resolved_local_models,
            models_catalog=loaded_models,
        )
    ready_cloud = _variants.exclude_paused_defaults(
        clean_slots(doctor.get("ready_cloud_slots")), paused_ids, explicit_union
    )
    all_cloud = exclude_quarantined_defaults(
        ready_cloud, quarantined_ids, explicit_union, probe_quarantined=probe_quarantined
    )
    scoped_local, scoped_cloud, selected, skipped = filter_scoped_slots(
        all_local, all_cloud, clean_scope, explicit_union
    )
    return _variants.build_discovery_result(
        clean_scope=clean_scope,
        scoped_local=scoped_local,
        scoped_cloud=scoped_cloud,
        selected=selected,
        explicit_clean=explicit_clean,
        skipped=skipped,
        skipped_duplicates=skipped_duplicates,
        paused_ids=paused_ids,
        quarantined_ids=quarantined_ids,
        resolved_local_models=resolved_local_models,
        resolved_local_endpoints=resolved_local_endpoints,
        loaded_models=loaded_models,
        doctor=doctor,
        all_local=all_local,
        all_cloud=all_cloud,
        backends=resolved_backends(doctor),
        paused_from_doctor=clean_slots(doctor.get("paused_slots")),
    )


def build_targeted_sweep_jobs(  # noqa: PLR0913
    *,
    discovery: Mapping[str, Any],
    cases: Sequence[Mapping[str, Any]],
    passes: int,
    checker_slot_id: str | None,
    rotate_checker: bool,
    all_variants: Sequence[tuple[str, str]],
    keep_sel: bool,
    local_counts: Mapping[Any, int] | None,
    exp_pairs: set[tuple[str, str]],
    loaded_models: Any,
    routing_feedback: Mapping[str, Any] | None,
    quota_state: Mapping[str, Any] | None,
    rem_ms: float | None,
    targeting_mode: str,
    coverage: Any,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Schedule sweep jobs, apply coverage targeting, and enforce pass-1 local fairness."""
    raw_jobs = schedule_sweep_jobs(
        discovery,
        cases,
        passes=passes,
        checker_slot_id=checker_slot_id,
        rotate_checker=rotate_checker,
        variant_specs=all_variants,
        include_selected_with_variants=keep_sel,
        local_sample_counts=local_counts,
        explore_variant_pairs=exp_pairs,
        models_catalog=loaded_models,
        feedback=routing_feedback,
        quota_state=quota_state,
        remaining_wall_clock_ms=rem_ms,
        targeting_mode=targeting_mode,
    )
    return apply_coverage_targeting_to_jobs(
        raw_jobs,
        coverage=coverage,
        discovery=discovery,
        mode=targeting_mode,
        remaining_wall_clock_ms=rem_ms,
        local_sample_counts=local_counts,
        feedback=routing_feedback,
        models_catalog=loaded_models,
    )


def attach_sweep_runtime_ctx(  # noqa: PLR0913
    ctx: dict[str, Any],
    *,
    quota_state: Mapping[str, Any] | None,
    exp_plan: Mapping[str, Any] | None,
    local_counts: Mapping[Any, int] | None,
    targeting_meta: Mapping[str, Any],
    quota_state_path: Path | None = None,
    watchlist_path: Path | str | None = None,
    routing_feedback: Mapping[str, Any] | None = None,
    analytics_db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Attach optional quota, constrained-pool, watchlist, telemetry, and targeting ctx fields."""
    optional = (
        ("quota_state", quota_state),
        ("quota_state_path", quota_state_path),
        ("watchlist_path", watchlist_path),
        ("local_tag_sample_counts", local_counts),
        ("routing_feedback", routing_feedback if isinstance(routing_feedback, Mapping) else None),
    )
    ctx.update({k: v for k, v in optional if v is not None})
    if exp_plan and exp_plan.get("constrained_pool_keys"):
        ctx["constrained_pool_keys"] = exp_plan["constrained_pool_keys"]
    if (wh_path := resolve_warehouse_path(Path("."), analytics_db_path)) is not None:
        ctx["warehouse_signals"] = warehouse_signals(wh_path)
    ctx["targeting_summary"] = targeting_meta
    return ctx


__all__ = [
    "append_sweep_halt_trace",
    "assemble_discovery_from_doctor",
    "assemble_eval_sweep_report",
    "attach_sweep_postrun_metadata",
    "attach_sweep_runtime_ctx",
    "build_targeted_sweep_jobs",
    "finalize_sweep_report",
    "sweep_report_status",
    "write_routing_feedback_json",
]
