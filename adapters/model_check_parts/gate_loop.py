"""Unified Drafter-Checker-Gate loop entrypoint emitting redacted metrics and trajectories."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.budget import CycleBudgetConfig, CycleBudgetTracker
from adapters.contracts import SecretResolver
from adapters.transport import HttpProbeCallable, HttpTransportCallable

from .budget_hook import (
    build_budget_halted_loop_report,
    ensure_budget_tracker,
    finalize_gate_loop_report,
)
from .constants import DEFAULT_HARNESSES_CATALOG_PATH, DEFAULT_ROUTERS_CATALOG_PATH
from .evaluation import (
    build_metrics_rollup,
    classify_checker_agreement,
    evaluate_drafter_checker_gates,
)
from .loop_fallback import (
    _RESOLVER_CTX_KEYS,
    _resolve_live_usage_snapshot,
    execute_drafter_and_checker_with_failover,
)
from .namespace import live_model_check
from .reports import _load_optional_json_catalog
from .routing import resolve_feedback_for_run
from .slot_resolution import resolve_slots_with_optional_feedback
from .telemetry import build_gate_loop_trajectory
from .verdict import (
    effective_distinct_checker as _effective_distinct_checker,
)
from .verdict import resolve_audit_verdict_checker_config


def _load_optional_catalog(
    supplied: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None, default_path: Path
) -> Mapping[str, Any] | Sequence[Mapping[str, Any]] | None:
    return supplied if supplied is not None else _load_optional_json_catalog(default_path)


def _resolve_loop_harness_profile(
    harness_id: str, harnesses_catalog_path: Path = DEFAULT_HARNESSES_CATALOG_PATH
) -> dict[str, Any]:
    """Load the matching harness profile from ``harnesses_catalog_path`` or a baseline fallback."""
    loaded = _load_optional_json_catalog(harnesses_catalog_path)
    raw_harnesses = loaded.get("harnesses") if isinstance(loaded, Mapping) else None
    if isinstance(raw_harnesses, list):
        for entry in raw_harnesses:
            if isinstance(entry, Mapping) and str(entry.get("harness_id", "")) == harness_id:
                return dict(entry)
    weights = {
        "gate_pass_bonus": 1.0,
        "escalation_penalty": -0.5,
        "block_penalty": -1.0,
        "cost_penalty_weight": -0.1,
        "latency_penalty_weight": -0.02,
    }
    return {
        "harness_id": harness_id,
        "default_router_id": "deterministic_rule_router",
        "rl_tuning": {"policy_mode": "deterministic_only", "reward_weights": weights},
    }


def _apply_diversity_gate_hits(
    gate_summary: dict[str, Any],
    diversity_hits: Sequence[str],
    agreement_status: str,
    agreement_summary: str,
) -> tuple[str, str]:
    if not diversity_hits:
        return agreement_status, agreement_summary
    gate_summary["checks_run"].append("distinct_model_family_gate")
    gate_summary["hits"].extend(
        {
            "gate_id": "distinct_model_family_gate",
            "failure_id": "distinct_model_family_violation",
            "detail": str(detail),
        }
        for detail in diversity_hits
    )
    gate_summary["hit_count"] = len(gate_summary["hits"])
    gate_summary["passed"] = False
    if "distinct_model_family_violation" not in gate_summary["failure_ids"]:
        gate_summary["failure_ids"].append("distinct_model_family_violation")
    return "blocked", f"distinct_model_family_gate blocked checker invocation: {diversity_hits[0]}"


def _merge_attempted_models(metrics: dict[str, Any], attempted_models: Sequence[str]) -> None:
    """Record every attempted slot in ``metrics['attempted_models']`` preserving attempt order."""
    combined = (*attempted_models, *metrics.get("attempted_models", []))
    metrics["attempted_models"] = list(
        dict.fromkeys(c.strip() for c in combined if isinstance(c, str) and c.strip())
    )


def _execute_or_halt(  # noqa: PLR0913
    tracker: CycleBudgetTracker | None,
    resolved_drafter: str,
    resolved_checker: str,
    *,
    profile: Mapping[str, Any],
    step_name: str,
    goal: Mapping[str, Any] | None,
    routing_summary: dict[str, Any],
    working_usage: dict[str, Any] | None,
    execution_ctx: Mapping[str, Any],
    telemetry_callback: Callable[[dict[str, Any]], None] | None,
    trajectory_log_path: Path | str | None,
    trajectory_schema_path: Path | str | None,
    output_path: Path | str | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Run drafter+checker or return a halted report immediately when budget guardrails trip."""
    halt_kw: dict[str, Any] = {
        "profile": profile,
        "step_name": step_name,
        "goal": goal,
        "routing_summary": routing_summary,
        "telemetry_callback": telemetry_callback,
        "trajectory_log_path": trajectory_log_path,
        "trajectory_schema_path": trajectory_schema_path,
        "output_path": output_path,
    }
    if tracker is not None and not tracker.check_before_call().allowed:
        return None, build_budget_halted_loop_report(tracker, **halt_kw)
    outcome = execute_drafter_and_checker_with_failover(
        resolved_drafter,
        resolved_checker,
        routing_summary=routing_summary,
        working_usage=working_usage,
        ctx=execution_ctx,
    )
    if tracker is not None and tracker.halted:
        return None, build_budget_halted_loop_report(
            tracker,
            drafter=outcome["drafter"],
            checker=outcome["mismatch_checker"],
            **halt_kw,
        )
    return outcome, None


def run_drafter_checker_gate_loop(  # noqa: PLR0913
    prompt: str,
    input_text: str = "",
    *,
    drafter_slot_id: str | None = None,
    checker_slot_id: str | None = None,
    checker_prompt: str = (
        "Inspect the draft against the prompt and input text and identify any mismatches."
    ),
    harness_id: str = "dev",
    step_name: str = "drafter_checker_gate",
    goal: Mapping[str, Any] | None = None,
    checker_goal: Mapping[str, Any] | None = None,
    usage_snapshot: Mapping[str, Any] | None = None,
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    routers_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    model_capabilities: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    secret_resolver: SecretResolver | None = None,
    drafter_overrides: Mapping[str, Any] | None = None,
    checker_overrides: Mapping[str, Any] | None = None,
    expect_step_decision: bool = False,
    expect_audit_verdict: bool = False,
    enforce_positive_framing: bool = True,
    extra_gate_checker: Callable[[Mapping[str, Any]], Sequence[str]] | None = None,
    probe_first: bool = False,
    auto_probe: bool = False,
    routing_feedback: Mapping[str, Any] | None = None,
    routing_feedback_path: Path | str | None = None,
    preferred_secret_backend: str | None = None,
    env_getter: Callable[[str], str | None] | None = None,
    allowed_model_statuses: Collection[str] = ("active", "planned"),
    prefer_distinct_checker: bool = True,
    allow_same_family: bool = False,
    telemetry_callback: Callable[[dict[str, Any]], None] | None = None,
    trajectory_log_path: Path | str | None = None,
    harnesses_catalog_path: Path = DEFAULT_HARNESSES_CATALOG_PATH,
    trajectory_schema_path: Path | str | None = None,
    output_path: Path | str | None = None,
    http_transport: HttpTransportCallable | None = None,
    probe_transport: HttpProbeCallable | None = None,
    environment: str = "local",
    budget_tracker: CycleBudgetTracker | None = None,
    budget_config: CycleBudgetConfig | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute one unified Drafter-Checker-Gate loop with redacted rollups and RL telemetry.

    Unpinned slots skip open quota cooldowns and prefer fresh Pareto and domain scores.
    """
    loaded_models = _load_optional_catalog(
        models_catalog, live_model_check("DEFAULT_MODELS_CATALOG_PATH")
    )
    if loaded_models is None:
        raise ValueError("models catalog is required for run_drafter_checker_gate_loop")
    loaded_routers = _load_optional_catalog(routers_catalog, DEFAULT_ROUTERS_CATALOG_PATH)
    loaded_secrets = _load_optional_catalog(
        secrets_catalog, live_model_check("DEFAULT_SECRETS_CATALOG_PATH")
    )
    secrets_map = loaded_secrets if isinstance(loaded_secrets, Mapping) else None
    effective_checker_prompt, checker_sys_instruction = resolve_audit_verdict_checker_config(
        checker_prompt, expect_audit_verdict
    )
    active_tracker = ensure_budget_tracker(
        budget_tracker,
        budget_config,
        harness_id=harness_id,
        harnesses_catalog_path=harnesses_catalog_path,
    )
    profile = _resolve_loop_harness_profile(harness_id, harnesses_catalog_path)
    execution_ctx: dict[str, Any] = {
        "prompt": prompt,
        "input_text": input_text,
        "checker_prompt": effective_checker_prompt,
        "drafter_slot_id": drafter_slot_id,
        "checker_slot_id": checker_slot_id,
        "goal": goal,
        "checker_goal": checker_goal,
        "loaded_models": loaded_models,
        "loaded_routers": loaded_routers,
        "secrets_catalog": secrets_map,
        "model_capabilities": model_capabilities,
        "onboarding_profiles": onboarding_profiles,
        "secret_resolver": secret_resolver,
        "drafter_overrides": drafter_overrides,
        "checker_overrides": checker_overrides,
        "expect_step_decision": expect_step_decision,
        "expect_audit_verdict": expect_audit_verdict,
        "checker_system_instruction": checker_sys_instruction,
        "probe_first": probe_first,
        "auto_probe": auto_probe,
        "preferred_secret_backend": preferred_secret_backend,
        "env_getter": env_getter,
        "allowed_model_statuses": allowed_model_statuses,
        "prefer_distinct_checker": prefer_distinct_checker,
        "allow_same_family": bool(allow_same_family),
        "http_transport": http_transport,
        "probe_transport": probe_transport,
        "environment": environment,
        "budget_tracker": active_tracker,
    }
    working_usage, auto_probed, resolved_secret_backends = _resolve_live_usage_snapshot(
        usage_snapshot, loaded_models, execution_ctx
    )
    execution_ctx["resolved_secret_backends"] = resolved_secret_backends
    effective_distinct = (
        _effective_distinct_checker(
            prefer_distinct_checker, checker_slot_id, auto_probed, working_usage
        )
        if allow_same_family
        else True
    )
    active_feedback = resolve_feedback_for_run(
        routing_feedback=routing_feedback,
        routing_feedback_path=routing_feedback_path,
        auto_probe=auto_probe,
        drafter_slot_id=drafter_slot_id,
        checker_slot_id=checker_slot_id,
    )
    execution_ctx["routing_feedback"] = active_feedback
    resolved_drafter, resolved_checker, routing_summary = resolve_slots_with_optional_feedback(
        drafter_slot_id=drafter_slot_id,
        checker_slot_id=checker_slot_id,
        models_catalog=loaded_models,
        routers_catalog=loaded_routers,
        usage_snapshot=working_usage,
        feedback=active_feedback,
        prefer_distinct_checker=effective_distinct,
        resolver_kwargs={key: execution_ctx[key] for key in _RESOLVER_CTX_KEYS},
        loaded_local_models=execution_ctx.get("loaded_local_models"),
        allow_same_family=bool(allow_same_family),
    )
    routing_summary["usage_snapshot_auto_probed"] = auto_probed
    if resolved_secret_backends:
        routing_summary["resolved_secret_backends"] = dict(resolved_secret_backends)
    execution_outcome, halted_report = _execute_or_halt(
        active_tracker,
        resolved_drafter,
        resolved_checker,
        profile=profile,
        step_name=step_name,
        goal=goal,
        routing_summary=routing_summary,
        working_usage=working_usage,
        execution_ctx=execution_ctx,
        telemetry_callback=telemetry_callback,
        trajectory_log_path=trajectory_log_path,
        trajectory_schema_path=trajectory_schema_path,
        output_path=output_path,
    )
    if halted_report is not None or execution_outcome is None:
        return halted_report or {}
    drafter, checker = execution_outcome["drafter"], execution_outcome["mismatch_checker"]
    working_usage = execution_outcome["usage_snapshot"]
    failover_occurred = bool(execution_outcome["failover_occurred"])
    routing_summary["failover_occurred"] = failover_occurred
    gate_summary = evaluate_drafter_checker_gates(
        drafter,
        checker,
        expect_step_decision=expect_step_decision,
        enforce_positive_framing=enforce_positive_framing,
        extra_gate_checker=extra_gate_checker,
    )
    agreement_status, agreement_summary = classify_checker_agreement(
        drafter, checker, gate_summary, strict_audit_verdict=expect_audit_verdict
    )
    agreement_status, agreement_summary = _apply_diversity_gate_hits(
        gate_summary,
        list(execution_outcome.get("diversity_gate_hits") or ()),
        agreement_status,
        agreement_summary,
    )
    metrics = build_metrics_rollup(drafter, checker)
    _merge_attempted_models(metrics, execution_outcome["attempted_models"])
    trajectory = build_gate_loop_trajectory(
        profile=profile,
        step_name=step_name,
        goal=goal,
        drafter=drafter,
        checker=checker,
        agreement_status=agreement_status,
        gate_summary=gate_summary,
        metrics=metrics,
        routing_summary=routing_summary,
        trajectory_schema_path=trajectory_schema_path,
        budget_tracker=active_tracker,
    )
    return finalize_gate_loop_report(
        agreement_status=agreement_status,
        agreement_summary=agreement_summary,
        routing_summary=routing_summary,
        drafter=drafter,
        checker=checker,
        gate_summary=gate_summary,
        metrics=metrics,
        trajectory=trajectory,
        telemetry_callback=telemetry_callback,
        trajectory_log_path=trajectory_log_path,
        trajectory_schema_path=trajectory_schema_path,
        active_tracker=active_tracker,
        include_usage=auto_probed or failover_occurred,
        working_usage=working_usage,
        output_path=output_path,
    )


__all__ = ["run_drafter_checker_gate_loop"]
