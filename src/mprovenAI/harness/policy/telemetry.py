"""Telemetry redaction settings, goal complexity, and RL trajectory record construction."""

from collections.abc import Mapping, Sequence
from typing import Any

from mprovenAI.harness.policy.constants import (
    VALID_DELEGATION_TIERS,
    VALID_GOAL_COMPLEXITIES,
    VALID_PACING_MODES,
    VALID_ROADBLOCK_PERSISTENCE_MODES,
    VALID_USAGE_UPDATE_MODES,
)
from mprovenAI.harness.policy.redaction import redact_payload_values, redact_sensitive_text
from mprovenAI.harness.policy.support import (
    _clean_string_list,
    _non_blank_str,
    _non_negative_int_or_default,
    _utc_now_iso,
)


def resolve_telemetry_redact_pii(
    profile: Mapping[str, Any],
    telemetry_catalog: Mapping[str, Mapping[str, Any]],
) -> bool:
    """Resolve fail-closed ``redact_pii`` policy from ``catalogs/telemetry.json``."""
    default_id = _non_blank_str(profile.get("default_telemetry_id"))
    if default_id is not None and default_id in telemetry_catalog:
        return bool(telemetry_catalog[default_id].get("redact_pii", True))
    return True


def normalize_goal_complexity(goal: Mapping[str, Any] | None) -> str:
    """Normalize goal complexity into the strict rl_trajectory_record enum."""
    raw = (
        str(goal.get("complexity", "standard")).strip().lower()
        if isinstance(goal, Mapping)
        else "standard"
    )
    return raw if raw in VALID_GOAL_COMPLEXITIES else "standard"


def _attach_comparative_telemetry(  # noqa: PLR0913
    event: dict[str, Any],
    *,
    input_tokens: int | None,
    output_tokens: int | None,
    attempt_count: int | None,
    attempted_models: Sequence[str],
    pacing_mode: str | None,
    sleep_applied_ms: int | None,
    usage_update_mode: str | None,
    usage_updates_applied: int | None,
    selected_delegation_tier: str | None = None,
) -> None:
    """Attach optional token, retry, pacing, delegation, and usage-update telemetry cleanly."""
    clean_tier = _non_blank_str(selected_delegation_tier)
    if clean_tier in VALID_DELEGATION_TIERS:
        event["selected_delegation_tier"] = clean_tier
    if input_tokens is not None or output_tokens is not None:
        in_tok = _non_negative_int_or_default(input_tokens, 0)
        out_tok = _non_negative_int_or_default(output_tokens, 0)
        event["input_tokens"] = in_tok
        event["output_tokens"] = out_tok
        event["total_tokens"] = in_tok + out_tok
    if (
        isinstance(attempt_count, int)
        and not isinstance(attempt_count, bool)
        and attempt_count >= 1
    ):
        event["attempt_count"] = attempt_count
    cleaned_models = _clean_string_list(attempted_models, deduplicate=True)
    if cleaned_models:
        event["attempted_models"] = cleaned_models
    if _non_blank_str(pacing_mode) in VALID_PACING_MODES:
        event["pacing_mode"] = _non_blank_str(pacing_mode)
    if sleep_applied_ms is not None:
        event["sleep_applied_ms"] = _non_negative_int_or_default(sleep_applied_ms, 0)
    if _non_blank_str(usage_update_mode) in VALID_USAGE_UPDATE_MODES:
        event["usage_update_mode"] = _non_blank_str(usage_update_mode)
    if usage_updates_applied is not None:
        event["usage_updates_applied"] = _non_negative_int_or_default(usage_updates_applied, 0)


def build_trajectory_record(  # noqa: PLR0913
    *,
    profile: Mapping[str, Any],
    step_name: str,
    phase_before: str | None,
    phase_after: str | None,
    status: str,
    reward_signal: float,
    goal: Mapping[str, Any] | None = None,
    stages_executed: Sequence[str] = (),
    failure_ids: Sequence[str] = (),
    latency_ms: int = 0,
    episode_id: str | None = None,
    step_index: int | None = None,
    router_id: str | None = None,
    selected_model_id: str | None = None,
    selected_delegation_tier: str | None = None,
    propensity_score: float | None = None,
    estimated_cost_usd: float = 0.0,
    input_format_id: str | None = None,
    loop_topology_id: str | None = None,
    roadblock_persistence_mode: str | None = None,
    shadow_evaluation: Mapping[str, Any] | None = None,
    redact_pii: bool = True,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    attempt_count: int | None = None,
    attempted_models: Sequence[str] = (),
    pacing_mode: str | None = None,
    sleep_applied_ms: int | None = None,
    usage_update_mode: str | None = None,
    usage_updates_applied: int | None = None,
) -> dict[str, Any]:
    """Construct a schema-valid, redacted ``rl_trajectory_record`` for any step outcome."""
    rl_tuning = profile.get("rl_tuning")
    policy_mode = (
        str(rl_tuning.get("policy_mode", "deterministic_only"))
        if isinstance(rl_tuning, Mapping)
        else "deterministic_only"
    )
    event: dict[str, Any] = {
        "harness_id": str(profile["harness_id"]),
        "step_name": redact_sensitive_text(step_name, redact_pii=redact_pii),
        "phase_before": _non_blank_str(phase_before),
        "phase_after": _non_blank_str(phase_after),
        "status": status,
        "reward_signal": float(reward_signal),
        "goal_complexity": normalize_goal_complexity(goal),
        "timestamp_utc": _utc_now_iso(),
        "policy_mode": policy_mode,
        "selected_model_id": _non_blank_str(selected_model_id),
        "stages_executed": _clean_string_list(stages_executed),
        "failure_ids": _clean_string_list(failure_ids, deduplicate=True),
        "latency_ms": max(0, int(latency_ms)),
        "estimated_cost_usd": max(0.0, float(estimated_cost_usd)),
    }
    effective_router = _non_blank_str(router_id) or _non_blank_str(profile.get("default_router_id"))
    if effective_router is not None:
        event["router_id"] = effective_router
    if isinstance(propensity_score, int | float) and not isinstance(propensity_score, bool):
        event["propensity_score"] = max(0.0, min(1.0, float(propensity_score)))
    if _non_blank_str(input_format_id) is not None:
        event["input_format_id"] = _non_blank_str(input_format_id)
    if _non_blank_str(loop_topology_id) is not None:
        event["loop_topology_id"] = _non_blank_str(loop_topology_id)
    if _non_blank_str(roadblock_persistence_mode) in VALID_ROADBLOCK_PERSISTENCE_MODES:
        event["roadblock_persistence_mode"] = _non_blank_str(roadblock_persistence_mode)
    if isinstance(shadow_evaluation, Mapping):
        event["shadow_evaluation"] = dict(shadow_evaluation)
    clean_episode = _non_blank_str(episode_id)
    if clean_episode is not None:
        event["episode_id"] = clean_episode
    if isinstance(step_index, int) and not isinstance(step_index, bool) and step_index >= 1:
        event["step_index"] = step_index
    _attach_comparative_telemetry(
        event,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        attempt_count=attempt_count,
        attempted_models=attempted_models,
        pacing_mode=pacing_mode,
        sleep_applied_ms=sleep_applied_ms,
        usage_update_mode=usage_update_mode,
        usage_updates_applied=usage_updates_applied,
        selected_delegation_tier=selected_delegation_tier,
    )
    return dict(redact_payload_values(event, redact_pii=redact_pii))
