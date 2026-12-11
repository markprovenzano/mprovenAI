"""Harness loop constants, callback types, and per-step execution context."""

import time
from collections.abc import (
    Callable,
    Mapping,
    Sequence,
)
from dataclasses import (
    dataclass,
    field,
)
from pathlib import Path
from typing import Any

from mprovenAI.harness.routing import (
    MODELS_CATALOG_PATH,
    ROUTERS_CATALOG_PATH,
)
from mprovenAI.harness.runtime_policy import (
    DEFAULT_USAGE_UPDATE_POLICY,
    FAILURES_CATALOG_PATH,
    GATES_CATALOG_PATH,
    INPUT_FORMATS_CATALOG_PATH,
    MAX_LEDGER_ROADBLOCKS,
    RESILIENCE_CATALOG_PATH,
)
from mprovenAI.projection.project import SkillLoader

LEDGER_PATH = Path("ledger/current.json")
HARNESSES_CATALOG_PATH = Path("catalogs/harnesses.json")

VALID_EXECUTION_STAGES: tuple[str, ...] = (
    "load_state",
    "project_context",
    "pre_call_gates",
    "invoke_handler",
    "adversarial_review",
    "post_call_gates",
    "gate_ratchet_review",
    "human_approval_gate",
    "commit_state",
    "emit_telemetry",
)

STAGE_CANONICAL_RANK: dict[str, int] = {
    stage: idx for idx, stage in enumerate(VALID_EXECUTION_STAGES)
}

CORE_INVARIANT_STAGES: frozenset[str] = frozenset(
    {
        "load_state",
        "project_context",
        "pre_call_gates",
        "invoke_handler",
        "post_call_gates",
    }
)

DEFAULT_REWARD_WEIGHTS: dict[str, float] = {
    "gate_pass_bonus": 1.0,
    "iteration_cost_penalty": -0.05,
    "escalation_penalty": -0.5,
    "block_penalty": -1.0,
    "gate_penalty_scale": 1.0,
}

STAGE_TO_ROADBLOCK_SOURCE: dict[str, str] = {
    "pre_call_gates": "pre_call_gate",
    "post_call_gates": "post_call_gate",
    "adversarial_review": "adversarial_review",
    "human_approval_gate": "human_rejection",
    "invoke_handler": "handler_error",
}

StepHandler = Callable[[dict[str, Any]], Any]
ApprovalCallback = Callable[[Mapping[str, Any]], bool]
AdversarialCallback = Callable[[Mapping[str, Any]], Mapping[str, Any] | bool]
TelemetryCallback = Callable[[Mapping[str, Any]], None]
RoadblockCallback = Callable[[Mapping[str, Any]], None]
SleepFn = Callable[[float], None]
UsageSnapshotCallback = Callable[[Mapping[str, Any]], None]


@dataclass
class _StepContext:
    """Mutable per-step execution state passed across dynamic harness stages."""

    target_path: Path
    step_name: str
    profile: Mapping[str, Any]
    state: dict[str, Any] | None
    skill_names: Sequence[str] | None
    skill_loader: SkillLoader | None
    handler: StepHandler | None
    approval_callback: ApprovalCallback | None
    goal: Mapping[str, Any] | None = None
    adversarial_reviewer: AdversarialCallback | None = None
    telemetry_callback: TelemetryCallback | None = None
    roadblock_callback: RoadblockCallback | None = None
    ratchet_record: Mapping[str, Any] | None = None
    gates_catalog_path: Path = GATES_CATALOG_PATH
    failures_catalog_path: Path = FAILURES_CATALOG_PATH
    resilience_catalog_path: Path = RESILIENCE_CATALOG_PATH
    input_formats_catalog_path: Path = INPUT_FORMATS_CATALOG_PATH
    models_catalog_path: Path = MODELS_CATALOG_PATH
    routers_catalog_path: Path = ROUTERS_CATALOG_PATH
    resilience_policy_id: str | None = None
    input_format_id: str | None = None
    router_id: str | None = None
    shadow_router_id: str | None = None
    usage_snapshot: Mapping[str, Any] | None = None
    allow_planned_models: bool = False
    require_model_slot: bool = False
    sleep_fn: SleepFn | None = None
    pacing_mode: str | None = None
    usage_update_mode: str | None = None
    usage_snapshot_callback: UsageSnapshotCallback | None = None
    base_dir: Path = Path(".")
    episode_id: str | None = None
    step_index: int | None = None
    input_formats: dict[str, dict[str, Any]] = field(default_factory=dict)
    active_input_format: dict[str, Any] | None = None
    active_loop_topology: dict[str, Any] | None = None
    roadblock_policy: dict[str, Any] = field(
        default_factory=lambda: {
            "mode": "ledger_embedded",
            "max_ledger_entries": MAX_LEDGER_ROADBLOCKS,
            "companion_log_path": "roadblocks.jsonl",
            "redact_secrets": True,
        }
    )
    resolved_roadblock_log_path: Path | None = None
    telemetry_redact_pii: bool = True
    working_usage_snapshot: dict[str, Any] | None = None
    active_pacing_mode: str = "schedule_only"
    active_usage_update_policy: dict[str, Any] = field(
        default_factory=lambda: dict(DEFAULT_USAGE_UPDATE_POLICY)
    )
    sleep_applied_ms: int = 0
    usage_updates_applied: int = 0
    usage_finalized: bool = False
    input_tokens: int = 0
    output_tokens: int = 0
    observed_cost_usd: float = 0.0
    observed_model_id: str | None = None
    observed_delegation_tier: str | None = None
    pending_failed_attempts: list[dict[str, Any]] = field(default_factory=list)
    routing_decision: dict[str, Any] | None = None
    started_monotonic: float = field(default_factory=time.monotonic)
    active_skills: tuple[str, ...] = ()
    projected: dict[str, Any] | None = None
    context: str = ""
    delta: Any = None
    new_state: dict[str, Any] | None = None
    committed: bool = False
    attempts: int = 1
    adversarial_outcome: dict[str, Any] | None = None
    ratchet_outcome: dict[str, Any] | None = None
    approval_decision: dict[str, Any] = field(default_factory=dict)
    telemetry_events: list[dict[str, Any]] = field(default_factory=list)
    gate_warnings: list[str] = field(default_factory=list)
    gate_penalties: list[float] = field(default_factory=list)
    failure_penalties: list[float] = field(default_factory=list)
    resilience_penalties: list[float] = field(default_factory=list)
    failure_ids: list[str] = field(default_factory=list)
    last_gate_id: str | None = None
    last_failure_id: str | None = None
    last_retryable: bool = False
    last_failure_policy_id: str | None = None
    retry_context: dict[str, Any] | None = None
    roadblocks: list[dict[str, Any]] = field(default_factory=list)
    roadblock_counts: dict[str, int] = field(default_factory=dict)
    executed_stages: list[str] = field(default_factory=list)
    circuit_breaker_tripped: bool = False
    active_resilience_policy_id: str | None = None
    backoff_schedule_ms: list[int] = field(default_factory=list)
    user_guidance: str | None = None
    attempted_models: list[str] = field(default_factory=list)
