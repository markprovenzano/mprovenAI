"""Async multi-slot eval sweep orchestration and slot discovery."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from adapters.budget import CycleBudgetConfig, CycleBudgetTracker
from adapters.contracts import DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH, SecretResolver
from adapters.eval_parts.benchmarks import benchmarks as _benchmarks
from adapters.eval_parts.canaries.skill_lift import compute_panel_provider_diversity
from adapters.eval_parts.execution import jobs as _jobs
from adapters.eval_parts.execution.slow_lane import invoke_sweep_doctor
from adapters.eval_parts.scheduling import exploration as _exp
from adapters.eval_parts.scheduling import variants as _variants
from adapters.eval_parts.scheduling.cases import (
    DEFAULT_MAX_CASES,
    DEFAULT_ROLES_CATALOG_PATH,
    DEFAULT_SKILLS_CATALOG_PATH,
    build_eval_cases,
    clean_slots,
    load_required_catalog,
)
from adapters.eval_parts.scheduling.coverage import CoverageSnapshot
from adapters.eval_parts.scheduling.local_schedule import append_discovered_local_variants
from adapters.eval_parts.scheduling.targeting import prepare_targeted_sweep_plan
from adapters.eval_parts.scoring import report_finalize as _fin
from adapters.eval_parts.scoring.metrics import RATE_LIMIT_STATUS_CODE
from adapters.eval_parts.scoring.version_provenance import compute_dataset_revision
from adapters.model_check_parts.constants import (
    DEFAULT_MODELS_CATALOG_PATH,
    DEFAULT_ROUTERS_CATALOG_PATH,
    DEFAULT_SECRETS_CATALOG_PATH,
)
from adapters.model_check_parts.gate_loop import run_drafter_checker_gate_loop
from adapters.model_check_parts.reports import _ensure_safe_output_path, _load_optional_json_catalog
from adapters.onboarding_parts.discovery import run_runtime_doctor
from adapters.quota_parts.trickle import resolve_default_max_concurrency
from adapters.transport import HttpProbeCallable, HttpTransportCallable

VALID_SWEEP_SCOPES = frozenset({"all", "cloud", "local"})

DEFAULT_MAX_CONCURRENCY = resolve_default_max_concurrency()

DEFAULT_EVAL_HARNESS_ID = "dev"

DoctorRunner = Callable[..., Mapping[str, Any]]

GateLoopRunner = Callable[..., Mapping[str, Any]]


def _opt_catalog(supplied: Any, path: Path) -> Any:
    return supplied if supplied is not None else _load_optional_json_catalog(path)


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
    paused_ids, doctor = invoke_sweep_doctor(
        loaded_models,
        explicit_union,
        doctor_runner=doctor_runner or run_runtime_doctor,
        secrets_catalog=_opt_catalog(secrets_catalog, secrets_catalog_path),
        onboarding_profiles=_opt_catalog(onboarding_profiles, onboarding_profiles_path),
        preferred_secret_backend=preferred_secret_backend,
        secret_resolver=secret_resolver,
        env_getter=env_getter,
        probe_transport=probe_transport,
    )
    return _fin.assemble_discovery_from_doctor(
        clean_scope=clean_scope,
        doctor=doctor,
        loaded_models=loaded_models,
        explicit_clean=explicit_clean,
        explicit_union=explicit_union,
        variant_slots=variant_slots,
        paused_ids=paused_ids,
        probe_quarantined=probe_quarantined,
        routing_feedback=routing_feedback,
        routing_feedback_path=routing_feedback_path,
    )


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
    include_formats: bool = False,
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
    cleared_retired_models: Sequence[str] | None = None,
    quota_state: Mapping[str, Any] | None = None,
    quota_state_path: Path | None = None,
    watchlist_path: Path | str | None = None,
    include_reviewer_canaries: bool = False,
    job_timeout_seconds: float | None = None,
    targeting: str | None = None,
    analytics_db_path: Path | str | None = None,
    coverage_snapshot: CoverageSnapshot | None = None,
    stop_event: threading.Event | None = None,
    deadline_utc: datetime | str | None = None,
    deadline_clock: Callable[[], datetime] | None = None,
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
    loaded_secrets = _opt_catalog(secrets_catalog, DEFAULT_SECRETS_CATALOG_PATH)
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
    active_tracker = _jobs.init_sweep_tracker(harness_id, budget_tracker, budget_config)
    coverage, targeting_mode, local_counts = prepare_targeted_sweep_plan(
        targeting=targeting,
        coverage_snapshot=coverage_snapshot,
        analytics_db_path=analytics_db_path,
        routing_feedback=routing_feedback,
        routing_feedback_path=routing_feedback_path,
        explicit_slots=explicit_slots,
        variant_specs=variant_specs,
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
        include_formats=include_formats,
        include_reviewer_canaries=include_reviewer_canaries,
        coverage=coverage,
        targeting_mode=targeting_mode,
    )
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
        cleared_retired_models=cleared_retired_models,
        quota_state=quota_state,
        quota_state_path=quota_state_path,
        coverage=coverage,
        targeting_mode=targeting_mode,
    )
    keep_sel = keep_sel or append_discovered_local_variants(
        all_variants,
        discovery,
        scope=scope,
        variant_specs=variant_specs,
        explicit_slots=explicit_slots,
    )
    rem_s = active_tracker.remaining_wall_clock_seconds()
    exp_pairs = _exp.extract_exploration_variant_pairs(exp_plan)
    jobs, targeting_meta = _fin.build_targeted_sweep_jobs(
        discovery=discovery,
        cases=cases,
        passes=int(passes),
        checker_slot_id=checker_slot_id,
        rotate_checker=rotate_checker,
        all_variants=all_variants,
        keep_sel=keep_sel,
        local_counts=local_counts,
        exp_pairs=exp_pairs,
        loaded_models=loaded_models,
        routing_feedback=routing_feedback,
        quota_state=quota_state,
        rem_ms=rem_s * 1000.0 if rem_s is not None else None,
        targeting_mode=targeting_mode,
        coverage=coverage,
    )
    dataset_rev = compute_dataset_revision(cases)
    panel_div = compute_panel_provider_diversity(
        discovery["selected_slots"], loaded_models, harness_id=harness_id, stakes="high"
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
        custom_gate_loop_runner=gate_loop_runner is not None,
        dataset_revision=dataset_rev,
        panel_provider_diversity=panel_div,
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
        explore_variant_pairs=exp_pairs,
        job_timeout_seconds=job_timeout_seconds,
        stop_event=stop_event,
        deadline_utc=deadline_utc,
        deadline_clock=deadline_clock,
    )
    _fin.attach_sweep_runtime_ctx(
        ctx,
        quota_state=quota_state,
        quota_state_path=quota_state_path,
        watchlist_path=watchlist_path,
        exp_plan=exp_plan,
        local_counts=local_counts,
        targeting_meta=targeting_meta,
        routing_feedback=_variants.resolve_sweep_feedback(routing_feedback, routing_feedback_path),
        analytics_db_path=analytics_db_path,
    )
    runs = _jobs.run_scheduled_jobs(jobs, ctx=ctx, max_concurrency=int(max_concurrency))
    return _fin.finalize_sweep_report(
        runs=runs,
        ctx=ctx,
        discovery=discovery,
        cases=cases,
        loaded_models=loaded_models,
        explore_state_path=explore_state_path,
        panel_div=panel_div,
        exp_plan=exp_plan,
        all_variants=all_variants,
        benchmark=benchmark,
        dataset_rev=dataset_rev,
        active_tracker=active_tracker,
        passes=int(passes),
        max_concurrency=int(max_concurrency),
        elapsed_ms=int((time.monotonic() - started) * 1000),
        safe_log=safe_log,
    )


__all__ = [
    "DEFAULT_EVAL_HARNESS_ID",
    "DEFAULT_MAX_CASES",
    "DEFAULT_MAX_CONCURRENCY",
    "DEFAULT_ROLES_CATALOG_PATH",
    "DEFAULT_SKILLS_CATALOG_PATH",
    "DoctorRunner",
    "GateLoopRunner",
    "RATE_LIMIT_STATUS_CODE",
    "VALID_SWEEP_SCOPES",
    "build_eval_cases",
    "discover_sweep_slots",
    "run_eval_sweep",
]
