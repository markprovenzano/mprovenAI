"""Resilience policy resolution, bounded retries, pacing, and plain-English guidance."""

import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.policy.constants import (
    DEFAULT_OFFLINE_COOLDOWN_SECONDS,
    DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS,
    DEFAULT_RESILIENCE_POLICY,
    DEFAULT_USAGE_UPDATE_POLICY,
    FAILURES_CATALOG_PATH,
    VALID_PACING_MODES,
    VALID_USAGE_UPDATE_MODES,
)
from mprovenAI.harness.policy.loaders import load_runtime_failures
from mprovenAI.harness.policy.redaction import redact_sensitive_text
from mprovenAI.harness.policy.support import (
    _extract_penalty,
    _non_blank_str,
    _non_negative_int_or_default,
)


def resolve_resilience_policy(
    profile: Mapping[str, Any],
    policies: Mapping[str, Mapping[str, Any]],
    *,
    explicit_policy_id: str | None = None,
    failure_policy_id: str | None = None,
) -> dict[str, Any]:
    """Resolve the active resilience policy from explicit override, failure link, or profile."""
    if explicit_policy_id and explicit_policy_id in policies:
        return dict(policies[explicit_policy_id])
    if failure_policy_id and failure_policy_id in policies:
        candidate = policies[failure_policy_id]
        if candidate.get("status") == "active":
            return dict(candidate)
    default_id = profile.get("default_resilience_policy_id")
    if isinstance(default_id, str) and default_id.strip() in policies:
        return dict(policies[default_id.strip()])
    return dict(DEFAULT_RESILIENCE_POLICY)


def _extract_retry_triggers(policy: Mapping[str, Any]) -> set[str]:
    """Return normalized non-blank retry trigger tokens declared on a resilience policy."""
    raw_triggers = policy.get("retry_triggers")
    if not isinstance(raw_triggers, list):
        return set()
    return {str(item).strip() for item in raw_triggers if isinstance(item, str) and item.strip()}


def lookup_failure_metadata(
    failure_id: str,
    failures_path: Path = FAILURES_CATALOG_PATH,
) -> dict[str, Any]:
    """Look up catalog rl_penalty, retryable flag, and resilience_policy_id for ``failure_id``."""
    failures, _errors = load_runtime_failures(failures_path)
    for entry in failures:
        if str(entry.get("failure_id", "")).strip() == failure_id:
            penalty = _extract_penalty(entry, "rl_penalty")
            raw_policy = entry.get("resilience_policy_id")
            policy_id = (
                raw_policy.strip() if isinstance(raw_policy, str) and raw_policy.strip() else None
            )
            return {
                "found": True,
                "rl_penalty": penalty,
                "retryable": entry.get("retryable") is True,
                "resilience_policy_id": policy_id,
                "recovery_action": str(entry.get("recovery_action", "block_step")),
            }
    return {
        "found": False,
        "rl_penalty": None,
        "retryable": False,
        "resilience_policy_id": None,
        "recovery_action": "block_step",
    }


def should_retry_failure(
    policy: Mapping[str, Any],
    *,
    stage_name: str,
    failure_ids: Sequence[str],
    gate_id: str | None,
    retryable: bool,
) -> bool:
    """Return True when a failed stage qualifies for bounded retry under ``policy``."""
    max_retries = int(policy.get("max_retries", 0))
    if max_retries <= 0 or stage_name not in {
        "invoke_handler",
        "post_call_gates",
        "adversarial_review",
    }:
        return False
    if stage_name in {"invoke_handler", "post_call_gates"} and not retryable:
        return False
    triggers = _extract_retry_triggers(policy)
    if "*" in triggers or (gate_id and gate_id in triggers):
        return True
    if any(fid in triggers for fid in failure_ids):
        return True
    stage_trigger = (
        "adversarial_challenge_failed"
        if stage_name == "adversarial_review"
        else ("model_unavailable" if stage_name == "invoke_handler" else "schema_validation_failed")
    )
    return stage_trigger in triggers


def _route_unavailability_guidance(
    routing_decision: Mapping[str, Any] | None,
    failure_ids: Sequence[str],
) -> str | None:
    """Extract redacted routing guidance when zero model slots were eligible."""
    if not isinstance(routing_decision, Mapping):
        return None
    route_guidance = routing_decision.get("user_guidance")
    if (
        isinstance(route_guidance, str)
        and route_guidance.strip()
        and routing_decision.get("selected_model_id") is None
        and any(
            fid in {"rate_limit_exceeded", "model_unavailable", "endpoint_unreachable"}
            for fid in failure_ids
        )
    ):
        return redact_sensitive_text(route_guidance.strip(), redact_pii=True)
    return None


def build_plain_english_guidance(  # noqa: PLR0913
    *,
    stage_error: str,
    failure_ids: Sequence[str] = (),
    circuit_breaker_tripped: bool = False,
    explicit_guidance: str | None = None,
    routing_decision: Mapping[str, Any] | None = None,
) -> str:
    """Build concise, affirmative, redacted plain-English guidance for a blocked step."""
    route_msg = _route_unavailability_guidance(routing_decision, failure_ids)
    if isinstance(explicit_guidance, str) and explicit_guidance.strip():
        message = redact_sensitive_text(explicit_guidance.strip(), redact_pii=True)
    elif route_msg is not None:
        message = route_msg
    elif circuit_breaker_tripped:
        message = (
            "Automatic retries halted cleanly after repeated failures while preserving the disk "
            "Ledger intact. Inspect the captured roadblock record, verify local or routed model "
            "availability, and retry once the underlying issue is resolved."
        )
    elif "human_approval_required" in stage_error:
        message = (
            "Explicit human approval is required ahead of committing this change. Review the "
            "proposed step delta and approve or adjust the request to continue."
        )
    elif "rate_limit_exceeded" in failure_ids:
        message = (
            "The selected model slot reached its rate or quota ceiling. Wait for quota cooldown, "
            "switch to a local slot in catalogs/models.json, or adjust budget limits."
        )
    elif any(
        fid in {"provider_timeout", "model_unavailable", "endpoint_unreachable"}
        for fid in failure_ids
    ):
        message = (
            "The selected model endpoint is offline, unreachable, or timed out while keeping "
            "the disk Ledger intact. Start a local inference runtime or choose another reachable "
            "slot in catalogs/models.json."
        )
    else:
        message = (
            "A deterministic safety or schema gate blocked this microstep while preserving the "
            "disk Ledger intact. Review the blocked reason and roadblock record, adjust the "
            "input or catalog configuration, and rerun."
        )
    return message


def compute_backoff_ms(policy: Mapping[str, Any], retry_attempt: int) -> int:
    """Compute a deterministic retry delay in milliseconds from resilience policy settings."""
    strategy = str(policy.get("backoff_strategy", "none")).strip().lower()
    base = max(0, int(policy.get("base_delay_ms", 0)))
    if strategy == "none" or base == 0 or retry_attempt < 1:
        return 0
    if strategy == "fixed":
        return base
    return int(base * (2 ** (retry_attempt - 1)))


def resolve_pacing_mode(
    policy: Mapping[str, Any] | None = None,
    *,
    goal: Mapping[str, Any] | None = None,
    explicit_mode: str | None = None,
) -> tuple[str | None, str | None]:
    """Resolve retry pacing mode from explicit override, goal_context, or resilience catalog."""
    requested = _non_blank_str(explicit_mode)
    if requested is None and isinstance(goal, Mapping):
        requested = _non_blank_str(goal.get("pacing_mode"))
    if requested is None and isinstance(policy, Mapping):
        requested = _non_blank_str(policy.get("pacing_mode"))
    active_mode = (requested or "schedule_only").lower()
    if active_mode not in VALID_PACING_MODES:
        return (
            None,
            f"pacing_mode {active_mode!r} outside allowed modes {sorted(VALID_PACING_MODES)}",
        )
    return active_mode, None


def resolve_usage_update_policy(
    policy: Mapping[str, Any] | None = None,
    *,
    goal: Mapping[str, Any] | None = None,
    explicit_mode: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve live ``usage_snapshot`` update policy from override, goal, or resilience catalog."""
    raw_block = policy.get("usage_update_policy") if isinstance(policy, Mapping) else None
    base: Mapping[str, Any] = (
        raw_block if isinstance(raw_block, Mapping) else DEFAULT_USAGE_UPDATE_POLICY
    )
    catalog_mode = (_non_blank_str(base.get("mode")) or "none").lower()
    requested = _non_blank_str(explicit_mode)
    if requested is None and isinstance(goal, Mapping):
        requested = _non_blank_str(goal.get("usage_update_mode"))
    active_mode = (requested or catalog_mode).lower()
    if active_mode not in VALID_USAGE_UPDATE_MODES:
        return (
            None,
            f"usage_update_mode {active_mode!r} outside allowed modes "
            f"{sorted(VALID_USAGE_UPDATE_MODES)}",
        )

    rl_default = DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS if active_mode != "none" else 0
    off_default = DEFAULT_OFFLINE_COOLDOWN_SECONDS if active_mode != "none" else 0
    raw_rl = _non_negative_int_or_default(base.get("rate_limit_cooldown_seconds"), rl_default)
    raw_off = _non_negative_int_or_default(base.get("offline_cooldown_seconds"), off_default)
    if active_mode != "none" and catalog_mode == "none" and raw_rl == 0 and raw_off == 0:
        raw_rl = DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS
        raw_off = DEFAULT_OFFLINE_COOLDOWN_SECONDS
    mark_degraded = bool(
        base.get("mark_degraded_on_timeout", active_mode != "none" and catalog_mode == "none")
    )
    return (
        {
            "mode": active_mode,
            "rate_limit_cooldown_seconds": raw_rl,
            "offline_cooldown_seconds": raw_off,
            "mark_degraded_on_timeout": mark_degraded,
        },
        None,
    )


def apply_retry_pacing(
    delay_ms: int,
    *,
    pacing_mode: str,
    sleep_fn: Callable[[float], None] | None = None,
) -> int:
    """Invoke ``sleep_fn`` (or ``time.sleep``) strictly when ``pacing_mode`` is sleep_enabled."""
    bounded_ms = max(0, int(delay_ms))
    if pacing_mode == "sleep_enabled" and bounded_ms > 0:
        sleeper = time.sleep if sleep_fn is None else sleep_fn
        sleeper(bounded_ms / 1000.0)
        return bounded_ms
    return 0
