"""Catalog-driven adaptive microstep harness.

Dynamically resolves the active harness profile from ``catalogs/harnesses.json``,
evaluates active ``pre_call`` and ``post_call`` catalog gates and Failure catalog
safeguards, enforces declarative ``approval_policy`` and bounded resilience retries,
captures deduplicated roadblock records, emits schema-valid RL trajectory records
across passing and blocked outcomes, and maintains atomic disk Ledger replayability.

Focused helpers live under ``mprovenAI.harness.loop`` and stay re-exported here.
"""

from mprovenAI.harness.handlers.init import handle as init_handler
from mprovenAI.harness.loop import (
    CORE_INVARIANT_STAGES,
    DEFAULT_REWARD_WEIGHTS,
    HARNESSES_CATALOG_PATH,
    LEDGER_PATH,
    STAGE_CANONICAL_RANK,
    STAGE_HANDLERS,
    STAGE_TO_ROADBLOCK_SOURCE,
    VALID_EXECUTION_STAGES,
    AdversarialCallback,
    ApprovalCallback,
    RoadblockCallback,
    SleepFn,
    StepHandler,
    TelemetryCallback,
    UsageSnapshotCallback,
    build_execution_sequence,
    compute_step_reward,
    load_bounded_branching_policy,
    load_harnesses_catalog,
    load_state,
    merge_branch_deltas,
    resolve_effective_max_iterations,
    resolve_harness_profile,
    rollback_parent_step,
    run_bounded_branching_subloops,
    run_loop,
    run_step,
)
from mprovenAI.projection.project import render_projected_prompt

__all__ = [
    "CORE_INVARIANT_STAGES",
    "DEFAULT_REWARD_WEIGHTS",
    "HARNESSES_CATALOG_PATH",
    "LEDGER_PATH",
    "STAGE_CANONICAL_RANK",
    "STAGE_HANDLERS",
    "STAGE_TO_ROADBLOCK_SOURCE",
    "VALID_EXECUTION_STAGES",
    "AdversarialCallback",
    "ApprovalCallback",
    "RoadblockCallback",
    "SleepFn",
    "StepHandler",
    "TelemetryCallback",
    "UsageSnapshotCallback",
    "build_execution_sequence",
    "compute_step_reward",
    "init_handler",
    "load_bounded_branching_policy",
    "load_harnesses_catalog",
    "load_state",
    "merge_branch_deltas",
    "rollback_parent_step",
    "run_bounded_branching_subloops",
    "render_projected_prompt",
    "resolve_effective_max_iterations",
    "resolve_harness_profile",
    "run_loop",
    "run_step",
]
