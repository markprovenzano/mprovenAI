"""Unified Drafter-Checker-Gate loop entrypoint emitting redacted metrics and trajectories."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.contracts import SecretResolver
from adapters.quota import attach_quota_status
from adapters.transport import HttpProbeCallable, HttpTransportCallable
from mprovenAI.harness.runtime_policy import build_trajectory_record, redact_payload_values

from .constants import DEFAULT_HARNESSES_CATALOG_PATH, DEFAULT_ROUTERS_CATALOG_PATH
from .evaluation import (
    build_metrics_rollup,
    classify_checker_agreement,
    evaluate_drafter_checker_gates,
)
from .feedback_routing import resolve_feedback_for_run
from .loop_fallback import (
    _RESOLVER_CTX_KEYS,
    _resolve_live_usage_snapshot,
    execute_drafter_and_checker_with_failover,
)
from .namespace import live_model_check
from .reports import _load_optional_json_catalog, _write_json_report
from .slot_resolution import resolve_slots_with_optional_feedback
from .telemetry_log import (
    append_trajectory_jsonl,
    collect_loop_failure_ids,
    validate_and_redact_trajectory,
)
from .verdict import resolve_audit_verdict_checker_config
from .verdict_repair import effective_distinct_checker as _effective_distinct_checker


def _load_optional_catalog(
    supplied: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None, default_path: Path
) -> Mapping[str, Any] | Sequence[Mapping[str, Any]] | None:
    """Return ``supplied`` catalog or load ``default_path`` from a file or shard directory."""
    if supplied is not None:
        return supplied
    return _load_optional_json_catalog(default_path)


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


def _compute_loop_reward(
    profile: Mapping[str, Any], agreement_status: str, metrics: Mapping[str, Any]
) -> float:
    """Compute a catalog-weighted scalar reward signal from agreement, cost, and latency."""
    rl_tuning = profile.get("rl_tuning")
    raw_weights = rl_tuning.get("reward_weights") if isinstance(rl_tuning, Mapping) else None
    weights: Mapping[str, Any] = raw_weights if isinstance(raw_weights, Mapping) else {}
    gate_pass = float(weights.get("gate_pass_bonus", 1.0))
    if agreement_status == "agreed":
        base_reward = gate_pass
    elif agreement_status == "disagreement_flagged":
        base_reward = gate_pass + float(weights.get("escalation_penalty", -0.5))
    else:
        base_reward = float(weights.get("block_penalty", -1.0))
    cost_w = float(weights.get("cost_penalty_weight", -0.1))
    lat_w = float(weights.get("latency_penalty_weight", -0.02))
    cost_term = cost_w * float(metrics.get("estimated_cost_usd", 0.0))
    lat_term = lat_w * min(float(metrics.get("total_latency_ms", 0)) / 1000.0, 60.0) / 60.0
    return round(base_reward + cost_term + lat_term, 6)


def _build_gate_loop_trajectory(  # noqa: PLR0913
    *,
    profile: Mapping[str, Any],
    step_name: str,
    goal: Mapping[str, Any] | None,
    drafter: Mapping[str, Any],
    checker: Mapping[str, Any] | None,
    agreement_status: str,
    gate_summary: Mapping[str, Any],
    metrics: Mapping[str, Any],
    routing_summary: Mapping[str, Any],
    trajectory_schema_path: Path | str | None = None,
) -> dict[str, Any]:
    """Build, redact, and schema-validate one ``rl_trajectory_record`` payload."""
    traj_status = "blocked" if agreement_status == "blocked" else "reviewed"
    failure_ids = collect_loop_failure_ids(drafter, checker, gate_summary)
    reward_signal = _compute_loop_reward(profile, agreement_status, metrics)

    drafter_id = str(drafter.get("model_id", "")).strip() or None
    checker_id = (
        str(checker.get("model_id", "")).strip() or None if isinstance(checker, Mapping) else None
    )
    raw_tier = drafter.get("delegation_tier")
    clean_tier = raw_tier.strip() if isinstance(raw_tier, str) and raw_tier.strip() else None

    record = build_trajectory_record(
        profile=profile,
        step_name=step_name,
        phase_before="DRAFT_AND_CHECK",
        phase_after="REVIEWED" if traj_status == "reviewed" else None,
        status=traj_status,
        reward_signal=reward_signal,
        goal=goal,
        stages_executed=["draft", "mismatch_check", "deterministic_gates", "emit_telemetry"],
        failure_ids=failure_ids,
        latency_ms=int(metrics["total_latency_ms"]),
        router_id=routing_summary.get("router_id"),
        selected_model_id=drafter_id,
        selected_delegation_tier=clean_tier,
        estimated_cost_usd=float(metrics["estimated_cost_usd"]),
        input_tokens=int(metrics["input_tokens"]),
        output_tokens=int(metrics["output_tokens"]),
        attempt_count=max(1, len(metrics["attempted_models"])),
        attempted_models=metrics["attempted_models"],
        redact_pii=True,
    )
    gate_hit_ids = [
        str(item["gate_id"])
        for item in gate_summary.get("hits", [])
        if isinstance(item, Mapping) and str(item.get("gate_id", "")).strip()
    ]
    record["checker_evaluation"] = {
        "drafter_model_id": drafter_id,
        "checker_model_id": checker_id,
        "agreement_status": agreement_status,
        "gate_passed": bool(gate_summary.get("passed", False)),
        "gate_hit_count": int(gate_summary.get("hit_count", 0)),
        "gate_hits": gate_hit_ids,
        **{
            k: int(metrics[k])
            for k in ("drafter_latency_ms", "checker_latency_ms", "total_latency_ms")
        },
    }
    return validate_and_redact_trajectory(record, schema_path=trajectory_schema_path)


def _merge_attempted_models(metrics: dict[str, Any], attempted_models: Sequence[str]) -> None:
    """Record every attempted slot in ``metrics['attempted_models']`` preserving attempt order."""
    combined = (*attempted_models, *metrics.get("attempted_models", []))
    metrics["attempted_models"] = list(
        dict.fromkeys(c.strip() for c in combined if isinstance(c, str) and c.strip())
    )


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
    telemetry_callback: Callable[[dict[str, Any]], None] | None = None,
    trajectory_log_path: Path | str | None = None,
    harnesses_catalog_path: Path = DEFAULT_HARNESSES_CATALOG_PATH,
    trajectory_schema_path: Path | str | None = None,
    output_path: Path | str | None = None,
    http_transport: HttpTransportCallable | None = None,
    probe_transport: HttpProbeCallable | None = None,
    environment: str = "local",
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
        "http_transport": http_transport,
        "probe_transport": probe_transport,
        "environment": environment,
    }
    working_usage, auto_probed, resolved_secret_backends = _resolve_live_usage_snapshot(
        usage_snapshot, loaded_models, execution_ctx
    )
    execution_ctx["resolved_secret_backends"] = resolved_secret_backends
    effective_distinct = _effective_distinct_checker(
        prefer_distinct_checker, checker_slot_id, auto_probed, working_usage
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
    )
    routing_summary["usage_snapshot_auto_probed"] = auto_probed
    if resolved_secret_backends:
        routing_summary["resolved_secret_backends"] = dict(resolved_secret_backends)
    execution_outcome = execute_drafter_and_checker_with_failover(
        resolved_drafter,
        resolved_checker,
        routing_summary=routing_summary,
        working_usage=working_usage,
        ctx=execution_ctx,
    )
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
    metrics = build_metrics_rollup(drafter, checker)
    _merge_attempted_models(metrics, execution_outcome["attempted_models"])
    trajectory = _build_gate_loop_trajectory(
        profile=_resolve_loop_harness_profile(harness_id, harnesses_catalog_path),
        step_name=step_name,
        goal=goal,
        drafter=drafter,
        checker=checker,
        agreement_status=agreement_status,
        gate_summary=gate_summary,
        metrics=metrics,
        routing_summary=routing_summary,
        trajectory_schema_path=trajectory_schema_path,
    )
    if telemetry_callback is not None:
        telemetry_callback(dict(trajectory))
    logged_trajectory_path = (
        append_trajectory_jsonl(trajectory_log_path, trajectory, schema_path=trajectory_schema_path)
        if trajectory_log_path is not None
        else None
    )

    report: dict[str, Any] = {
        "status": "blocked" if agreement_status == "blocked" else "ok",
        "agreement_status": agreement_status,
        "agreement_summary": agreement_summary,
        "routing": routing_summary,
        "routing_feedback_applied": bool(routing_summary.get("routing_feedback_applied", False)),
        "drafter": drafter,
        "mismatch_checker": checker,
        "gates": gate_summary,
        "metrics": metrics,
        **{
            k: metrics[k]
            for k in ("input_tokens", "output_tokens", "estimated_cost_usd", "total_latency_ms")
        },
        "rl_trajectory_record": trajectory,
        "trajectory_log_path": logged_trajectory_path,
        "catalogs_mutated": False,
        "saved_output_path": None,
    }
    if (auto_probed or failover_occurred) and working_usage is not None:
        report["usage_snapshot"] = dict(working_usage)
    attach_quota_status(report)
    redacted_report = dict(redact_payload_values(report, redact_pii=True))
    redacted_report["saved_output_path"] = _write_json_report(redacted_report, output_path)
    return redacted_report
