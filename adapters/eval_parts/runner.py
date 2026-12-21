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
from .jobs import init_sweep_tracker, run_scheduled_jobs, sweep_report_status
from .metrics import RATE_LIMIT_STATUS_CODE
from .quarantine import exclude_quarantined_defaults, quarantined_slot_ids_from_feedback
from .variants import (
    attach_slot_upstream_models,
    deduplicate_local_slots,
    exclude_paused_defaults,
    parse_variant_specs,
    paused_slot_ids,
    resolve_selected_labels,
    resolve_sweep_feedback,
    slot_upstream_map,
    unpause_explicit_for_probe,
)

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
    paused_ids = paused_slot_ids(loaded_models)
    probe_models = (
        unpause_explicit_for_probe(loaded_models, set(explicit_union))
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
    live_fb = resolve_sweep_feedback(routing_feedback, routing_feedback_path)
    quarantined_ids = quarantined_slot_ids_from_feedback(live_fb)
    all_local = exclude_quarantined_defaults(
        exclude_paused_defaults(
            clean_slots(doctor.get("ready_local_slots")), paused_ids, explicit_union
        ),
        quarantined_ids,
        explicit_union,
        probe_quarantined=probe_quarantined,
    )
    resolved_local_models = dict(doctor.get("resolved_local_models") or {})
    resolved_local_endpoints = dict(doctor.get("resolved_local_endpoints") or {})
    skipped_duplicates: list[dict[str, Any]] = []
    if not variant_slots:
        all_local, skipped_duplicates = deduplicate_local_slots(
            all_local,
            resolved_endpoints=resolved_local_endpoints,
            resolved_models=resolved_local_models,
            models_catalog=loaded_models,
        )
    all_cloud = exclude_quarantined_defaults(
        exclude_paused_defaults(
            clean_slots(doctor.get("ready_cloud_slots")), paused_ids, explicit_union
        ),
        quarantined_ids,
        explicit_union,
        probe_quarantined=probe_quarantined,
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
        "slot_upstream_models": slot_upstream_map(doctor, loaded_models),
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
) -> dict[str, Any]:
    """Run an async multi-slot eval sweep with VRAM-safe local serialization and digest."""
    if int(passes) < 1 or int(max_concurrency) < 1:
        raise ValueError("passes and max_concurrency must each be at least 1")
    variant_specs = parse_variant_specs(variants)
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
    )
    jobs = schedule_sweep_jobs(
        discovery,
        cases,
        passes=int(passes),
        checker_slot_id=checker_slot_id,
        rotate_checker=rotate_checker,
        variant_specs=variant_specs,
    )
    active_tracker = init_sweep_tracker(harness_id, budget_tracker, budget_config)
    ctx: dict[str, Any] = {
        "local_slot_set": set(discovery["all_ready_local_slots"]),
        "models_catalog": loaded_models,
        "backends": discovery["resolved_secret_backends"],
        "preferred_secret_backend": preferred_secret_backend,
        "gate_loop_runner": gate_loop_runner or run_drafter_checker_gate_loop,
        "trajectory_log_path": safe_log,
        "catalogs_dir": catalogs_dir,
        "discovery": discovery,
        "budget_tracker": active_tracker,
        "resolved_local_models": dict(discovery.get("resolved_local_models") or {}),
        "resolved_local_endpoints": dict(discovery.get("resolved_local_endpoints") or {}),
        "slot_upstream_models": dict(discovery.get("slot_upstream_models") or {}),
        "rotate_checker": bool(rotate_checker)
        and not (checker_slot_id and checker_slot_id.strip()),
        "shared_loop_kwargs": {
            "harness_id": harness_id,
            "usage_snapshot": discovery["usage_snapshot"],
            "models_catalog": loaded_models,
            "routers_catalog": routers_catalog
            or _load_optional_json_catalog(DEFAULT_ROUTERS_CATALOG_PATH),
            "secrets_catalog": loaded_secrets,
            "model_capabilities": model_capabilities,
            "onboarding_profiles": onboarding_profiles,
            "secret_resolver": secret_resolver,
            "preferred_secret_backend": preferred_secret_backend,
            "env_getter": env_getter,
            "http_transport": http_transport,
            "probe_transport": probe_transport,
        },
    }
    runs = run_scheduled_jobs(jobs, ctx=ctx, max_concurrency=int(max_concurrency))
    summary = attach_slot_upstream_models(
        summarize_sweep_results(runs), discovery.get("slot_upstream_models") or {}
    )
    selected_labels = resolve_selected_labels(discovery, variant_specs)
    report: dict[str, Any] = {
        "status": sweep_report_status(active_tracker, runs),
        "halted": active_tracker.halted,
        "halt_reason": active_tracker.halt_reason,
        "budget_guardrails": active_tracker.snapshot(),
        "mode": "eval_sweep",
        "scope": discovery["scope"],
        "passes": int(passes),
        "max_concurrency": int(max_concurrency),
        "elapsed_ms": max(0, int((time.monotonic() - started) * 1000)),
        "selected_slots": selected_labels,
        "variants": [f"{s}={u}" for s, u in variant_specs],
        "paused_slots": discovery["paused_slots"],
        "quarantined_slots": discovery.get("quarantined_slots", []),
        "skipped_slots": discovery["skipped_slots"],
        "skipped_duplicate_aliases": discovery.get("skipped_duplicate_aliases", []),
        "case_ids": [str(case["case_id"]) for case in cases],
        "total_runs": len(runs),
        "runs": runs,
        "summary": summary,
        "routing_feedback": build_routing_feedback_snapshot(summary),
        "recommendations": derive_actionable_recommendations(summary),
        "trajectory_log_path": safe_log,
        "feedback_output_path": None,
        "catalogs_mutated": False,
    }
    if benchmark:
        benchmark_summary = build_benchmark_summary(runs)
        if benchmark_summary is not None:
            report["benchmark"] = benchmark_summary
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
