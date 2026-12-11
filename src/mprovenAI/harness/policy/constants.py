"""Catalog paths, allowed runtime enums, and default policy values."""

from pathlib import Path
from typing import Any

GATES_CATALOG_PATH = Path("catalogs/gates.json")


FAILURES_CATALOG_PATH = Path("catalogs/failures.json")


RESILIENCE_CATALOG_PATH = Path("catalogs/resilience.json")


INPUT_FORMATS_CATALOG_PATH = Path("catalogs/input_formats.json")


LOOP_TOPOLOGIES_CATALOG_PATH = Path("catalogs/loop_topologies.json")


TELEMETRY_CATALOG_PATH = Path("catalogs/telemetry.json")


ROADMAP_CATALOG_PATH = Path("catalogs/roadmap.json")


ROADMAP_COMPLETED_CATALOG_PATH = Path("catalogs/roadmap_completed.json")


ROADBLOCK_SCHEMA_PATH = Path("catalogs/schemas/roadblock_record.json")


RL_TRAJECTORY_SCHEMA_PATH = Path("catalogs/schemas/rl_trajectory_record.json")


PRIORITY_SIGNAL_KEYS: tuple[str, ...] = (
    "compounding_leverage",
    "unblocks_count",
    "risk_reduction",
    "readiness",
    "effort_inverse",
)


VALID_PRIORITY_TIE_BREAKERS: frozenset[str] = frozenset({"slice_id_asc", "catalog_order"})


WEIGHT_SUM_TOLERANCE = 1e-6


MAX_DEPENDENCY_BLOCKED_PENALTY = 2.0


DEFAULT_ROADMAP_PRIORITIZATION_POLICY: dict[str, Any] = {
    "policy_version": "0.1.0",
    "eligible_statuses": ["planned", "in_progress"],
    "deferred_statuses": ["deferred"],
    "enforce_dependency_readiness": True,
    "dependency_blocked_penalty": 0.5,
    "weights": {
        "compounding_leverage": 0.35,
        "unblocks_count": 0.2,
        "risk_reduction": 0.2,
        "readiness": 0.15,
        "effort_inverse": 0.1,
    },
    "tie_breaker": "slice_id_asc",
}


MAX_LEDGER_ROADBLOCKS = 25


MAX_ROADBLOCK_SUMMARY_CHARS = 240


VALID_ROADBLOCK_PERSISTENCE_MODES: frozenset[str] = frozenset(
    {
        "ledger_embedded",
        "companion_jsonl",
        "dual_ledger_and_jsonl",
        "callback_only",
    }
)


VALID_PACING_MODES: frozenset[str] = frozenset({"schedule_only", "sleep_enabled"})


VALID_USAGE_UPDATE_MODES: frozenset[str] = frozenset(
    {"none", "in_memory_retry", "propagate_to_caller"}
)


DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS = 60


DEFAULT_OFFLINE_COOLDOWN_SECONDS = 30


DEFAULT_USAGE_UPDATE_POLICY: dict[str, Any] = {
    "mode": "none",
    "rate_limit_cooldown_seconds": 0,
    "offline_cooldown_seconds": 0,
    "mark_degraded_on_timeout": False,
}


VALID_GOAL_COMPLEXITIES: frozenset[str] = frozenset({"minimal", "standard", "high_stakes"})


VALID_APPROVAL_MODES: frozenset[str] = frozenset(
    {"none", "on_mutation", "on_high_stakes", "always"}
)


VALID_ROADBLOCK_SOURCES: frozenset[str] = frozenset(
    {
        "pre_call_gate",
        "post_call_gate",
        "adversarial_review",
        "handler_error",
        "resilience_escalation",
        "human_rejection",
        "crawling_review",
    }
)


PRE_CALL_FAILURE_CHECK_TYPES: frozenset[str] = frozenset({"forbidden_keys", "regex_exclusion"})


PRE_CALL_TARGET_SCOPES: frozenset[str] = frozenset({"projected_context", "all", "*"})


POST_CALL_STEP_SCOPES: frozenset[str] = frozenset({"step_decision", "all", "*"})


POST_CALL_LEDGER_SCOPES: frozenset[str] = frozenset({"ledger/current.json", "ledger"})


DEFAULT_RESILIENCE_POLICY: dict[str, Any] = {
    "policy_id": "deterministic_gate_block",
    "retry_triggers": [],
    "escalation_sequence": ["block_step", "preserve_ledger", "surface_disagreement"],
    "max_retries": 0,
    "backoff_strategy": "none",
    "base_delay_ms": 0,
    "pacing_mode": "schedule_only",
    "usage_update_policy": dict(DEFAULT_USAGE_UPDATE_POLICY),
    "circuit_breaker_threshold": 1,
    "idempotency_required": True,
    "rl_reward_penalty": -1.0,
    "inject_error_trace": True,
    "expand_context_on_retry": False,
    "temperature_bump": 0.0,
    "retry_input_format_id": None,
    "emit_roadblock_on_trip": True,
    "status": "active",
}


VALID_DELEGATION_TIERS: frozenset[str] = frozenset(
    {"routine_local", "standard_balanced", "complex_reasoning", "extended_synthesis"}
)
