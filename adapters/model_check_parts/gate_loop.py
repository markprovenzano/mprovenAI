"""Unified Drafter-Checker-Gate loop entrypoint emitting redacted metrics and trajectories."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters import onboarding as _onboarding_mod
from adapters.contracts import SecretResolver, parse_secret_ref
from adapters.transport import HttpProbeCallable, HttpTransportCallable
from mprovenAI.harness.runtime_policy import (
    RL_TRAJECTORY_SCHEMA_PATH,
    build_trajectory_record,
    redact_payload_values,
    verify_telemetry_redaction,
)
from mprovenAI.harness.validate import load_schema, validate_payload

from .constants import DEFAULT_HARNESSES_CATALOG_PATH, DEFAULT_ROUTERS_CATALOG_PATH
from .evaluation import (
    build_metrics_rollup,
    classify_checker_agreement,
    evaluate_drafter_checker_gates,
)
from .namespace import live_model_check
from .reports import _load_json_catalog, _write_json_report
from .slot_resolution import resolve_drafter_and_checker_slots


def _load_optional_catalog(
    supplied: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None, default_path: Path
) -> Mapping[str, Any] | Sequence[Mapping[str, Any]] | None:
    if supplied is not None:
        return supplied
    return _load_json_catalog(default_path) if default_path.is_file() else None


def _resolve_loop_harness_profile(
    harness_id: str, harnesses_catalog_path: Path = DEFAULT_HARNESSES_CATALOG_PATH
) -> dict[str, Any]:
    if harnesses_catalog_path.is_file():
        raw_harnesses = _load_json_catalog(harnesses_catalog_path).get("harnesses")
        if isinstance(raw_harnesses, list):
            for entry in raw_harnesses:
                if isinstance(entry, Mapping) and str(entry.get("harness_id", "")) == harness_id:
                    return dict(entry)
    return {
        "harness_id": harness_id,
        "default_router_id": "deterministic_rule_router",
        "rl_tuning": {
            "policy_mode": "deterministic_only",
            "reward_weights": {
                "gate_pass_bonus": 1.0,
                "escalation_penalty": -0.5,
                "block_penalty": -1.0,
                "cost_penalty_weight": -0.1,
                "latency_penalty_weight": -0.02,
            },
        },
    }


def _compute_loop_reward(
    profile: Mapping[str, Any], agreement_status: str, metrics: Mapping[str, Any]
) -> float:
    rl_tuning = profile.get("rl_tuning")
    raw_weights = rl_tuning.get("reward_weights") if isinstance(rl_tuning, Mapping) else None
    w: Mapping[str, Any] = raw_weights if isinstance(raw_weights, Mapping) else {}
    pass_b, esc_p = float(w.get("gate_pass_bonus", 1.0)), float(w.get("escalation_penalty", -0.5))
    if agreement_status == "agreed":
        base = pass_b
    elif agreement_status == "disagreement_flagged":
        base = pass_b + esc_p
    else:
        base = float(w.get("block_penalty", -1.0))
    cost_term = float(w.get("cost_penalty_weight", -0.1)) * float(
        metrics.get("estimated_cost_usd", 0.0)
    )
    lat_s = float(metrics.get("total_latency_ms", 0)) / 1000.0
    lat_term = float(w.get("latency_penalty_weight", -0.02)) * min(lat_s, 60.0) / 60.0
    return round(base + cost_term + lat_term, 6)


def _collect_loop_failure_ids(
    drafter: Mapping[str, Any], checker: Mapping[str, Any] | None, gate_summary: Mapping[str, Any]
) -> list[str]:
    ids: list[str] = []
    for report in (drafter, checker):
        err = report.get("error") if isinstance(report, Mapping) else None
        fid = err.get("failure_id") if isinstance(err, Mapping) else None
        if isinstance(fid, str) and fid.strip():
            ids.append(fid.strip())
    ids.extend(
        f.strip() for f in gate_summary.get("failure_ids", []) if isinstance(f, str) and f.strip()
    )
    return list(dict.fromkeys(ids))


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
) -> dict[str, Any]:
    """Build, redact, and schema-validate one ``rl_trajectory_record`` payload."""
    traj_status = "blocked" if agreement_status == "blocked" else "reviewed"
    failure_ids = _collect_loop_failure_ids(drafter, checker, gate_summary)
    reward_signal = _compute_loop_reward(profile, agreement_status, metrics)

    drafter_id = str(drafter.get("model_id", "")).strip() or None
    checker_id = (
        str(checker.get("model_id", "")).strip() or None if isinstance(checker, Mapping) else None
    )
    delegation_tier = drafter.get("delegation_tier")
    clean_tier = (
        delegation_tier.strip()
        if isinstance(delegation_tier, str) and delegation_tier.strip()
        else None
    )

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
        "drafter_latency_ms": int(metrics["drafter_latency_ms"]),
        "checker_latency_ms": int(metrics["checker_latency_ms"]),
        "total_latency_ms": int(metrics["total_latency_ms"]),
    }
    redacted_record = dict(redact_payload_values(record, redact_pii=True))

    schema = load_schema(RL_TRAJECTORY_SCHEMA_PATH)
    schema_errors = validate_payload(redacted_record, schema)
    if schema_errors:
        raise ValueError(f"invalid rl_trajectory_record emitted: {schema_errors}")
    redaction_hits = verify_telemetry_redaction(redacted_record, check_pii=True)
    if redaction_hits:
        raise ValueError(f"unredacted telemetry detected: {redaction_hits}")
    return redacted_record


def _resolve_live_usage_snapshot(
    usage_snapshot: Mapping[str, Any] | None,
    loaded_models: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    opts: Mapping[str, Any],
) -> tuple[Mapping[str, Any] | None, bool]:
    """Build a live ``usage_snapshot`` when auto-probe or unpinned ``probe_first`` is active."""
    if usage_snapshot is not None:
        return usage_snapshot, False
    unpinned = opts["drafter_slot_id"] is None and opts["checker_slot_id"] is None
    if not (opts["auto_probe"] or (opts["probe_first"] and unpinned)):
        return None, False
    keys = (
        "secrets_catalog",
        "onboarding_profiles",
        "preferred_secret_backend",
        "probe_transport",
        "secret_resolver",
        "env_getter",
        "environment",
    )
    snap = _onboarding_mod.build_live_usage_snapshot(loaded_models, **{k: opts[k] for k in keys})
    return snap, True


def _apply_secret_backend_override(
    slot_id: str,
    overrides: Mapping[str, Any] | None,
    loaded_models: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    preferred_secret_backend: str | None,
) -> Mapping[str, Any] | None:
    """Rewrite an un-overridden slot secret reference to ``preferred_secret_backend`` when set."""
    pref = preferred_secret_backend.strip() if isinstance(preferred_secret_backend, str) else ""
    if not pref or (isinstance(overrides, Mapping) and overrides.get("secret_ref")):
        return overrides
    raw = loaded_models.get("models", []) if isinstance(loaded_models, Mapping) else loaded_models
    for entry in raw if isinstance(raw, Sequence) else ():
        if isinstance(entry, Mapping) and str(entry.get("model_id", "")).strip() == slot_id:
            sref = str(entry.get("secret_ref") or "").strip()
            if sref:
                try:
                    parsed = parse_secret_ref(sref)
                except ValueError:
                    return overrides
                return {
                    **(overrides or {}),
                    "secret_ref": f"secret://{pref}/{parsed.scope}/{parsed.key_name}",
                }
            break
    return overrides


def _effective_distinct_checker(
    prefer_distinct: bool, checker_slot_id: str | None, auto_probed: bool, usage: Any
) -> bool:
    """Permit single ready cloud slot reuse when live probing finds at most one healthy slot."""
    if not (prefer_distinct and auto_probed and checker_slot_id is None):
        return prefer_distinct
    models = usage.get("models", []) if isinstance(usage, Mapping) else []
    healthy = sum(
        1 for m in models if isinstance(m, Mapping) and m.get("health_status") == "healthy"
    )
    return healthy > 1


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
    enforce_positive_framing: bool = True,
    extra_gate_checker: Callable[[Mapping[str, Any]], Sequence[str]] | None = None,
    probe_first: bool = False,
    auto_probe: bool = False,
    preferred_secret_backend: str | None = None,
    env_getter: Callable[[str], str | None] | None = None,
    allowed_model_statuses: Collection[str] = ("active", "planned"),
    prefer_distinct_checker: bool = True,
    telemetry_callback: Callable[[dict[str, Any]], None] | None = None,
    output_path: Path | str | None = None,
    http_transport: HttpTransportCallable | None = None,
    probe_transport: HttpProbeCallable | None = None,
    environment: str = "local",
) -> dict[str, Any]:
    """Execute one unified Drafter-Checker-Gate loop with redacted rollups and RL telemetry."""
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
    probe_opts = {
        "auto_probe": auto_probe,
        "probe_first": probe_first,
        "drafter_slot_id": drafter_slot_id,
        "checker_slot_id": checker_slot_id,
        "secrets_catalog": secrets_map,
        "onboarding_profiles": onboarding_profiles,
        "preferred_secret_backend": preferred_secret_backend,
        "probe_transport": probe_transport,
        "secret_resolver": secret_resolver,
        "env_getter": env_getter,
        "environment": environment,
    }
    eff_usage, auto_probed = _resolve_live_usage_snapshot(usage_snapshot, loaded_models, probe_opts)
    eff_distinct = _effective_distinct_checker(
        prefer_distinct_checker, checker_slot_id, auto_probed, eff_usage
    )
    resolved_drafter, resolved_checker, routing_summary = resolve_drafter_and_checker_slots(
        drafter_slot_id=drafter_slot_id,
        checker_slot_id=checker_slot_id,
        models_catalog=loaded_models,
        routers_catalog=loaded_routers,
        model_capabilities=model_capabilities,
        onboarding_profiles=onboarding_profiles,
        goal=goal,
        checker_goal=checker_goal,
        usage_snapshot=eff_usage,
        allowed_model_statuses=allowed_model_statuses,
        prefer_distinct_checker=eff_distinct,
    )
    routing_summary["usage_snapshot_auto_probed"] = auto_probed
    eff_d_ovr = _apply_secret_backend_override(
        resolved_drafter, drafter_overrides, loaded_models, preferred_secret_backend
    )
    eff_c_ovr = _apply_secret_backend_override(
        resolved_checker, checker_overrides, loaded_models, preferred_secret_backend
    )

    pair_report = live_model_check("run_drafter_and_checker")(
        resolved_drafter,
        resolved_checker,
        prompt,
        input_text,
        checker_prompt=checker_prompt,
        models_catalog=loaded_models,
        secrets_catalog=secrets_map,
        model_capabilities=model_capabilities,
        onboarding_profiles=onboarding_profiles,
        secret_resolver=secret_resolver,
        drafter_overrides=eff_d_ovr,
        checker_overrides=eff_c_ovr,
        drafter_expect_json=expect_step_decision,
        probe_first=probe_first,
        output_path=None,
        http_transport=http_transport,
        probe_transport=probe_transport,
        environment=environment,
    )
    drafter = pair_report["drafter"]
    checker = pair_report["mismatch_checker"]

    gate_summary = evaluate_drafter_checker_gates(
        drafter,
        checker,
        expect_step_decision=expect_step_decision,
        enforce_positive_framing=enforce_positive_framing,
        extra_gate_checker=extra_gate_checker,
    )
    agreement_status, agreement_summary = classify_checker_agreement(drafter, checker, gate_summary)
    metrics = build_metrics_rollup(drafter, checker)
    profile = _resolve_loop_harness_profile(harness_id)
    trajectory = _build_gate_loop_trajectory(
        profile=profile,
        step_name=step_name,
        goal=goal,
        drafter=drafter,
        checker=checker,
        agreement_status=agreement_status,
        gate_summary=gate_summary,
        metrics=metrics,
        routing_summary=routing_summary,
    )
    if telemetry_callback is not None:
        telemetry_callback(dict(trajectory))

    report: dict[str, Any] = {
        "status": "blocked" if agreement_status == "blocked" else "ok",
        "agreement_status": agreement_status,
        "agreement_summary": agreement_summary,
        "routing": routing_summary,
        "drafter": drafter,
        "mismatch_checker": checker,
        "gates": gate_summary,
        "metrics": metrics,
        "input_tokens": metrics["input_tokens"],
        "output_tokens": metrics["output_tokens"],
        "estimated_cost_usd": metrics["estimated_cost_usd"],
        "total_latency_ms": metrics["total_latency_ms"],
        "rl_trajectory_record": trajectory,
        "catalogs_mutated": False,
        "saved_output_path": None,
    }
    if auto_probed and eff_usage is not None:
        report["usage_snapshot"] = dict(eff_usage)
    redacted_report = dict(redact_payload_values(report, redact_pii=True))
    redacted_report["saved_output_path"] = _write_json_report(redacted_report, output_path)
    return redacted_report
