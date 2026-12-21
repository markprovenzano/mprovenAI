"""Async multi-slot eval sweep runner with VRAM-safe local serialization."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.budget import CycleBudgetConfig, CycleBudgetTracker
from adapters.contracts import DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH, SecretResolver
from adapters.model_check_parts.constants import (
    DEFAULT_MODELS_CATALOG_PATH,
    DEFAULT_ROUTERS_CATALOG_PATH,
    DEFAULT_SECRETS_CATALOG_PATH,
)
from adapters.model_check_parts.gate_loop import run_drafter_checker_gate_loop
from adapters.model_check_parts.reports import _ensure_safe_output_path, _load_optional_json_catalog
from adapters.onboarding_parts.discovery import run_runtime_doctor
from adapters.quota import attach_quota_status
from adapters.transport import HttpProbeCallable, HttpTransportCallable
from mprovenAI.harness.runtime_policy import redact_payload_values

from . import benchmarks as _benchmarks
from . import exploration as _exp
from . import jobs as _jobs
from . import variants as _variants
from .baseline import build_benchmark_summary
from .cases import (
    DEFAULT_MAX_CASES,
    DEFAULT_ROLES_CATALOG_PATH,
    DEFAULT_SKILLS_CATALOG_PATH,
    build_eval_cases,
    clean_slots,
    filter_scoped_slots,
    load_required_catalog,
    resolved_backends,
    schedule_sweep_jobs,
)
from .digest import (
    build_routing_feedback_snapshot,
    derive_actionable_recommendations,
    summarize_sweep_results,
)
from .job_guards import sync_degraded_cooldowns_from_runs
from .metrics import RATE_LIMIT_STATUS_CODE
from .quarantine import exclude_quarantined_defaults, quarantined_slot_ids_from_feedback

VALID_SWEEP_SCOPES = frozenset({"all", "cloud", "local"})
DEFAULT_MAX_CONCURRENCY = 4
DEFAULT_EVAL_HARNESS_ID = "dev"

DoctorRunner = Callable[..., Mapping[str, Any]]
GateLoopRunner = Callable[..., Mapping[str, Any]]


def discover_sweep_slots(  # noqa: PLR0913
    scope: str = "all",
    explicit_slots: Sequence[str] = (),
    preferred_secret_backend: str | None = None,
    *,
    variant_slots: Sequence[str] = (),
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    models_catalog_path: Path = DEFAULT_MODELS_CATALOG_PATH,
    secrets_catalog_path: Path = DEFAULT_SECRETS_CATALOG_PATH,
    onboarding_profiles_path: Path = DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH,
    secret_resolver: SecretResolver | None = None,
    env_getter: Callable[[str], str | None] | None = None,
    probe_transport: HttpProbeCallable | None = None,
    doctor_runner: DoctorRunner | None = None,
    probe_quarantined: bool = False,
    routing_feedback: Mapping[str, Any] | None = None,
    routing_feedback_path: Path | str | None = None,
) -> dict[str, Any]:
    """Discover ready local and cloud slots dynamically via ``run_runtime_doctor``."""
    clean_scope = scope.strip().lower()
    if clean_scope not in VALID_SWEEP_SCOPES:
        raise ValueError(f"scope {scope!r} must be one of: {', '.join(sorted(VALID_SWEEP_SCOPES))}")
    loaded_models = load_required_catalog(models_catalog, models_catalog_path)
    explicit_clean = clean_slots(explicit_slots)
    explicit_union = clean_slots([*explicit_clean, *clean_slots(variant_slots)])
    paused_ids = _variants.paused_slot_ids(loaded_models)
    probe_models = (
        _variants.unpause_explicit_for_probe(loaded_models, set(explicit_union))
        if explicit_union
        else loaded_models
    )
    sec = (
        secrets_catalog
        if secrets_catalog is not None
        else _load_optional_json_catalog(secrets_catalog_path)
    )
    prof = (
        onboarding_profiles
        if onboarding_profiles is not None
        else _load_optional_json_catalog(onboarding_profiles_path)
    )
    doctor = dict(
        (doctor_runner or run_runtime_doctor)(
            probe_models,
            secrets_catalog=sec,
            onboarding_profiles=prof,
            preferred_secret_backend=preferred_secret_backend,
            secret_resolver=secret_resolver,
            env_getter=env_getter,
            probe_transport=probe_transport,
        )
    )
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
    usage = doctor.get("usage_snapshot")
    return {
        "scope": clean_scope,
        "local_slots": scoped_local,
        "cloud_slots": scoped_cloud,
        "selected_slots": selected,
        "explicit_base_slots": [s for s in explicit_clean if s in set(selected)],
        "skipped_slots": skipped,
        "skipped_duplicate_aliases": skipped_duplicates,
        "paused_slots": sorted(paused_ids | set(clean_slots(doctor.get("paused_slots")))),
        "quarantined_slots": sorted(quarantined_ids),
        "resolved_local_models": resolved_local_models,
        "resolved_local_endpoints": resolved_local_endpoints,
        "slot_upstream_models": _variants.slot_upstream_map(doctor, loaded_models),
        "all_ready_local_slots": all_local,
        "all_ready_cloud_slots": all_cloud,
        "all_ready_slots": [*all_local, *all_cloud],
        "resolved_secret_backends": resolved_backends(doctor),
        "usage_snapshot": dict(usage) if isinstance(usage, Mapping) else None,
        "doctor_status": str(doctor.get("status") or "unknown"),
        "catalogs_mutated": False,
    }


def run_eval_sweep(  # noqa: PLR0913
    *,
    scope: str = "all",
    explicit_slots: Sequence[str] = (),
    variants: Sequence[str] = (),
    checker_slot_id: str | None = None,
    rotate_checker: bool = False,
    passes: int = 1,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    include_roles: bool = False,
    include_skills: bool = False,
    max_cases: int = DEFAULT_MAX_CASES,
    trajectory_log_path: Path | str | None = None,
    preferred_secret_backend: str | None = None,
    harness_id: str = DEFAULT_EVAL_HARNESS_ID,
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    routers_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    roles_catalog: Mapping[str, Any] | None = None,
    skills_catalog: Mapping[str, Any] | None = None,
    model_capabilities: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    doctor_runner: DoctorRunner | None = None,
    gate_loop_runner: GateLoopRunner | None = None,
    secret_resolver: SecretResolver | None = None,
    env_getter: Callable[[str], str | None] | None = None,
    http_transport: HttpTransportCallable | None = None,
    probe_transport: HttpProbeCallable | None = None,
    benchmark: bool = False,
    suite_id: str | None = None,
    split: str = "dev",
    benchmarks_catalog: Mapping[str, Any] | None = None,
    catalogs_dir: Path | None = None,
    probe_quarantined: bool = False,
    routing_feedback: Mapping[str, Any] | None = None,
    routing_feedback_path: Path | str | None = None,
    budget_config: CycleBudgetConfig | Mapping[str, Any] | None = None,
    budget_tracker: CycleBudgetTracker | None = None,
    explore_discovered: bool = False,
    explore_split: str = _exp.DEFAULT_EXPLORE_SPLIT,
    explore_max_candidates: int = _exp.DEFAULT_EXPLORE_MAX_CANDIDATES,
    explore_max_per_provider: int | None = None,
    provider_cache_path: Path | str | None = None,
    explore_state_path: Path | str | None = None,
    quota_state: Mapping[str, Any] | None = None,
    quota_state_path: Path | None = None,
    include_reviewer_canaries: bool = False,
    job_timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Run an async multi-slot eval sweep with VRAM-safe local serialization and digest."""
    if int(passes) < 1 or int(max_concurrency) < 1:
        raise ValueError("passes and max_concurrency must each be at least 1")
    variant_specs = _variants.parse_variant_specs(variants)
    safe_log = (
        str(_ensure_safe_output_path(trajectory_log_path, catalogs_dir=catalogs_dir))
        if trajectory_log_path is not None
        else None
    )
    started = time.monotonic()
    loaded_models = load_required_catalog(models_catalog, DEFAULT_MODELS_CATALOG_PATH)
    loaded_secrets = (
        secrets_catalog
        if secrets_catalog is not None
        else _load_optional_json_catalog(DEFAULT_SECRETS_CATALOG_PATH)
    )
    discovery = discover_sweep_slots(
        scope,
        explicit_slots,
        preferred_secret_backend,
        variant_slots=[s for s, _ in variant_specs],
        models_catalog=loaded_models,
        secrets_catalog=loaded_secrets,
        onboarding_profiles=onboarding_profiles,
        secret_resolver=secret_resolver,
        env_getter=env_getter,
        probe_transport=probe_transport,
        doctor_runner=doctor_runner,
        probe_quarantined=probe_quarantined,
        routing_feedback=routing_feedback,
        routing_feedback_path=routing_feedback_path,
    )
    cases = _benchmarks.select_cases(
        benchmark,
        suite_id,
        benchmarks_catalog,
        include_roles,
        include_skills,
        max_cases,
        roles_catalog,
        skills_catalog,
        split=split,
        include_reviewer_canaries=include_reviewer_canaries,
    )
    active_tracker = _jobs.init_sweep_tracker(harness_id, budget_tracker, budget_config)
    exp_plan, all_variants, keep_sel = _exp.merge_exploration_targets(
        loaded_models,
        discovery,
        variant_specs,
        active_tracker.config.max_iterations,
        explore_discovered=explore_discovered,
        explore_split=explore_split,
        explore_max_candidates=explore_max_candidates,
        explore_max_per_provider=explore_max_per_provider,
        provider_cache_path=provider_cache_path,
        explore_state_path=explore_state_path,
        quota_state=quota_state,
        quota_state_path=quota_state_path,
    )
    jobs = schedule_sweep_jobs(
        discovery,
        cases,
        passes=int(passes),
        checker_slot_id=checker_slot_id,
        rotate_checker=rotate_checker,
        variant_specs=all_variants,
        include_selected_with_variants=keep_sel,
    )
    ctx = _variants.build_sweep_execution_context(
        discovery=discovery,
        loaded_models=loaded_models,
        loaded_secrets=loaded_secrets,
        routers_catalog=routers_catalog
        or _load_optional_json_catalog(DEFAULT_ROUTERS_CATALOG_PATH),
        model_capabilities=model_capabilities,
        onboarding_profiles=onboarding_profiles,
        preferred_secret_backend=preferred_secret_backend,
        gate_loop_runner=gate_loop_runner or run_drafter_checker_gate_loop,
        safe_log=safe_log,
        catalogs_dir=catalogs_dir,
        active_tracker=active_tracker,
        rotate_checker=rotate_checker,
        checker_slot_id=checker_slot_id,
        harness_id=harness_id,
        secret_resolver=secret_resolver,
        env_getter=env_getter,
        http_transport=http_transport,
        probe_transport=probe_transport,
        explore_variant_pairs=_exp.extract_exploration_variant_pairs(exp_plan),
        job_timeout_seconds=job_timeout_seconds,
    )
    runs = _jobs.run_scheduled_jobs(jobs, ctx=ctx, max_concurrency=int(max_concurrency))
    cooldowns_recorded = sync_degraded_cooldowns_from_runs(
        runs, models_catalog=loaded_models, explore_state_path=explore_state_path
    )
    summary = _variants.attach_slot_upstream_models(
        summarize_sweep_results(runs), discovery.get("slot_upstream_models") or {}
    )
    explore_recs = _exp.build_exploration_recommendations(runs, exp_plan)
    all_recs = list(dict.fromkeys([*explore_recs, *derive_actionable_recommendations(summary)]))
    report = _jobs.assemble_eval_sweep_report(
        tracker=active_tracker,
        discovery=discovery,
        cases=cases,
        runs=runs,
        summary=summary,
        selected_labels=_variants.resolve_selected_labels(discovery, all_variants),
        combined_variants=all_variants,
        routing_feedback=build_routing_feedback_snapshot(summary),
        all_recs=all_recs,
        explore_recs=explore_recs,
        exploration_plan=exp_plan,
        benchmark_summary=build_benchmark_summary(runs) if benchmark else None,
        passes=int(passes),
        max_concurrency=int(max_concurrency),
        elapsed_ms=int((time.monotonic() - started) * 1000),
        safe_log=safe_log,
    )
    if short_circuited := ctx.get("short_circuited_slots"):
        report["short_circuited_slots"] = dict(short_circuited)
    if cooldowns_recorded:
        report["degraded_cooldowns_recorded"] = cooldowns_recorded
    attach_quota_status(report)
    return dict(redact_payload_values(report, redact_pii=True))


__all__ = [
    "DEFAULT_EVAL_HARNESS_ID",
    "DEFAULT_MAX_CASES",
    "DEFAULT_MAX_CONCURRENCY",
    "DEFAULT_ROLES_CATALOG_PATH",
    "DEFAULT_SKILLS_CATALOG_PATH",
    "RATE_LIMIT_STATUS_CODE",
    "VALID_SWEEP_SCOPES",
    "DoctorRunner",
    "GateLoopRunner",
    "build_eval_cases",
    "discover_sweep_slots",
    "run_eval_sweep",
]
