"""Catalog-driven adaptive microstep harness.

Dynamically resolves the active harness profile from ``catalogs/harnesses.json``,
evaluates active ``pre_call`` and ``post_call`` catalog gates and Failure catalog
safeguards, enforces declarative ``approval_policy`` and bounded resilience retries,
captures deduplicated roadblock records, emits schema-valid RL trajectory records
across passing and blocked outcomes, and maintains atomic disk Ledger replayability.
"""

import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mprovenAI.harness.gates import evaluate_gate_ratchet
from mprovenAI.harness.handlers.init import handle as init_handler
from mprovenAI.harness.routing import (
    MODELS_CATALOG_PATH,
    ROUTERS_CATALOG_PATH,
    apply_usage_snapshot_update,
    route_from_catalogs,
)
from mprovenAI.harness.runtime_policy import (
    DEFAULT_USAGE_UPDATE_POLICY,
    FAILURES_CATALOG_PATH,
    GATES_CATALOG_PATH,
    INPUT_FORMATS_CATALOG_PATH,
    LOOP_TOPOLOGIES_CATALOG_PATH,
    MAX_LEDGER_ROADBLOCKS,
    RESILIENCE_CATALOG_PATH,
    TELEMETRY_CATALOG_PATH,
    GateEvaluationResult,
    append_roadblock_to_jsonl,
    apply_retry_pacing,
    apply_roadblock_persistence_to_ledger,
    build_plain_english_guidance,
    build_roadblock_record,
    build_trajectory_record,
    compute_backoff_ms,
    evaluate_approval_policy,
    evaluate_post_call_catalog_gates,
    evaluate_pre_call_catalog_gates,
    load_input_formats_catalog,
    load_loop_topologies_catalog,
    load_resilience_catalog,
    load_telemetry_catalog,
    lookup_failure_metadata,
    redact_sensitive_text,
    resolve_input_format,
    resolve_loop_topology,
    resolve_pacing_mode,
    resolve_resilience_policy,
    resolve_roadblock_persistence_policy,
    resolve_telemetry_redact_pii,
    resolve_usage_update_policy,
    should_retry_failure,
    verify_telemetry_redaction,
)
from mprovenAI.harness.skills import load_skill_summary, resolve_step_skills
from mprovenAI.harness.validate import validate_ledger_state
from mprovenAI.projection.project import (
    SkillLoader,
    estimate_token_count,
    project_ledger_slice,
    render_projected_prompt,
)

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


def _is_positive_int(value: Any) -> bool:
    """Return True when value is a positive integer excluding booleans."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _validate_harness_topology_fields(
    entry: Mapping[str, Any],
    harness_id: str,
    index: int,
    path: Path,
) -> str | None:
    """Confirm a harness entry omits retired inline stages and holds valid topology ID."""
    if "execution_stages" in entry:
        return (
            f"{path}: harnesses[{index}] ({harness_id}) defines retired inline "
            "execution_stages; specify default_loop_topology_id"
        )
    raw_topology_id = entry.get("default_loop_topology_id")
    if raw_topology_id is not None and (
        not isinstance(raw_topology_id, str) or not raw_topology_id.strip()
    ):
        return f"{path}: harnesses[{index}] ({harness_id}) invalid default_loop_topology_id"
    return None


def _validate_harness_bounds(
    entry: Mapping[str, Any],
    harness_id: str,
    index: int,
    path: Path,
) -> str | None:
    """Validate numeric loop limits, approval flag, stop_conditions, and mount fields."""
    for int_field in ("max_iterations", "loop_detection_threshold", "max_wall_clock_seconds"):
        if not _is_positive_int(entry.get(int_field)):
            return f"{path}: harnesses[{index}] ({harness_id}) invalid {int_field}"

    if not isinstance(entry.get("human_approval_gate"), bool):
        return f"{path}: harnesses[{index}] ({harness_id}) human_approval_gate must be boolean"

    stop_conditions = entry.get("stop_conditions")
    if not isinstance(stop_conditions, list) or any(
        not isinstance(item, str) or not item.strip() for item in stop_conditions
    ):
        return f"{path}: harnesses[{index}] ({harness_id}) invalid stop_conditions"

    mount = entry.get("filesystem_mount")
    if not isinstance(mount, str) or not mount.strip():
        return f"{path}: harnesses[{index}] ({harness_id}) missing valid filesystem_mount"

    return _validate_harness_topology_fields(entry, harness_id, index, path)


def _validate_harness_entry(entry: Any, index: int, path: Path) -> str | None:
    """Validate required fields and numeric bounds on one harness catalog entry."""
    if not isinstance(entry, dict):
        return f"{path}: harnesses[{index}] expected JSON object"

    harness_id = entry.get("harness_id")
    if not isinstance(harness_id, str) or not harness_id.strip():
        return f"{path}: harnesses[{index}] missing valid harness_id"

    harness_type = entry.get("harness_type")
    if not isinstance(harness_type, str) or not harness_type.strip():
        return f"{path}: harnesses[{index}] ({harness_id}) missing valid harness_type"

    return _validate_harness_bounds(entry, harness_id, index, path)


def load_harnesses_catalog(
    path: Path = HARNESSES_CATALOG_PATH,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Defensively load harness profiles and diagnostic errors from ``catalogs/harnesses.json``."""
    if not path.is_file():
        return [], [f"harnesses catalog missing: {path}"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [], [f"malformed or unreadable harnesses catalog ({path}): {exc}"]

    if not isinstance(data, dict):
        return [], [f"expected JSON object at root ({path})"]

    raw_harnesses = data.get("harnesses")
    if not isinstance(raw_harnesses, list):
        return [], [f"{path}: missing or invalid 'harnesses' array"]

    profiles: list[dict[str, Any]] = []
    errors: list[str] = []
    for index, entry in enumerate(raw_harnesses):
        error = _validate_harness_entry(entry, index, path)
        if error is not None:
            errors.append(error)
            continue
        profiles.append(entry)
    return profiles, errors


def resolve_harness_profile(
    harness_id: str | None = None,
    *,
    catalog_path: Path = HARNESSES_CATALOG_PATH,
) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve one validated harness profile by ID or select the active default profile."""
    profiles, errors = load_harnesses_catalog(catalog_path)
    if errors:
        return None, "; ".join(errors)

    if harness_id is not None:
        if not isinstance(harness_id, str) or not harness_id.strip():
            return None, "invalid harness_id: expected non-blank string"
        cleaned = harness_id.strip()
        for profile in profiles:
            if profile["harness_id"] == cleaned:
                return profile, None
        return None, f"harness profile missing from catalog: {cleaned}"

    active = [profile for profile in profiles if profile.get("status") == "active"]
    if not active:
        return None, f"zero active harness profiles in catalog: {catalog_path}"
    return active[0], None


def _derive_default_stages(profile: Mapping[str, Any]) -> list[str]:
    """Derive a dynamic stage sequence declaratively when execution_stages is omitted."""
    stages = [
        "load_state",
        "project_context",
        "pre_call_gates",
        "invoke_handler",
        "post_call_gates",
    ]
    approval = evaluate_approval_policy(profile)
    if approval["required"]:
        stages.append("human_approval_gate")
    if profile.get("filesystem_mount") != "read_only" and profile.get("harness_type") != "review":
        stages.append("commit_state")
    return stages


def _check_ordering_constraints(positions: Mapping[str, int]) -> str | None:
    """Enforce deterministic-gates-first and validated-commit stage ordering invariants."""
    prerequisites: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("project_context", ("load_state",)),
        ("pre_call_gates", ("project_context",)),
        ("invoke_handler", ("load_state", "project_context", "pre_call_gates")),
        ("adversarial_review", ("invoke_handler",)),
        ("post_call_gates", ("invoke_handler",)),
        ("gate_ratchet_review", ("post_call_gates",)),
        ("human_approval_gate", ("post_call_gates",)),
        ("commit_state", ("invoke_handler", "post_call_gates")),
        ("emit_telemetry", ("post_call_gates",)),
    )
    for stage, required_before in prerequisites:
        if stage not in positions:
            continue
        for dependency in required_before:
            if dependency not in positions or positions[dependency] > positions[stage]:
                return f"execution_stages invariant violated: {dependency} must precede {stage}"

    order_pairs: tuple[tuple[str, str], ...] = (
        ("adversarial_review", "post_call_gates"),
        ("gate_ratchet_review", "commit_state"),
        ("human_approval_gate", "commit_state"),
        ("commit_state", "emit_telemetry"),
    )
    for earlier, later in order_pairs:
        if earlier in positions and later in positions and positions[earlier] > positions[later]:
            return f"execution_stages invariant violated: {earlier} must precede {later}"
    return None


def _validate_stage_sequence(raw_stages: Any) -> tuple[tuple[str, ...], str | None]:
    """Validate stage names, uniqueness, and runtime ordering invariants."""
    if not isinstance(raw_stages, list) or not raw_stages:
        return (), "execution_stages must be a non-empty list of stage names"

    normalized: list[str] = []
    positions: dict[str, int] = {}
    for index, stage in enumerate(raw_stages):
        if not isinstance(stage, str) or stage not in VALID_EXECUTION_STAGES:
            return (), f"unknown execution stage: {stage!r}"
        if stage in positions:
            return (), f"duplicate execution stage: {stage}"
        positions[stage] = index
        normalized.append(stage)

    ordering_error = _check_ordering_constraints(positions)
    if ordering_error is not None:
        return (), ordering_error
    return tuple(normalized), None


def _insert_stage_canonically(stages: list[str], stage: str) -> None:
    """Insert an optional stage into ``stages`` preserving canonical execution ordering."""
    if stage in stages or stage not in STAGE_CANONICAL_RANK:
        return
    target_rank = STAGE_CANONICAL_RANK[stage]
    for idx, existing in enumerate(stages):
        if STAGE_CANONICAL_RANK.get(existing, 999) > target_rank:
            stages.insert(idx, stage)
            return
    stages.append(stage)


def _expand_stages_for_goal(
    stages: list[str],
    goal: Mapping[str, Any],
    allowed_optional: set[str],
) -> None:
    """Add requested optional stages when permitted by the profile's adaptive policy."""
    complexity = str(goal.get("complexity", "standard")).strip().lower()
    requested: list[str] = []
    if complexity == "high_stakes":
        requested.extend(["adversarial_review", "emit_telemetry"])
    if goal.get("require_adversarial_review") is True:
        requested.append("adversarial_review")
    if goal.get("require_gate_ratchet") is True:
        requested.append("gate_ratchet_review")
    if goal.get("record_trajectory") is True:
        requested.append("emit_telemetry")

    for stage in requested:
        if stage in allowed_optional:
            _insert_stage_canonically(stages, stage)


def _contract_stages_for_goal(
    stages: list[str],
    goal: Mapping[str, Any],
    contractible: set[str],
    *,
    approval_required: bool,
) -> list[str]:
    """Remove contractible stages for lightweight or read-only goals while preserving core gates."""
    complexity = str(goal.get("complexity", "standard")).strip().lower()
    to_remove: set[str] = set()
    if goal.get("read_only") is True and "commit_state" in contractible:
        to_remove.add("commit_state")
    if complexity == "minimal":
        for optional_stage in ("adversarial_review", "gate_ratchet_review", "emit_telemetry"):
            if optional_stage in contractible:
                to_remove.add(optional_stage)
    to_remove.difference_update(CORE_INVARIANT_STAGES)
    if approval_required:
        to_remove.discard("human_approval_gate")
    return [stage for stage in stages if stage not in to_remove]


def _string_set_or_default(value: Any, default: set[str]) -> set[str]:
    """Return a set of strings when value is a list, otherwise return default."""
    if not isinstance(value, list):
        return set(default)
    return {item for item in value if isinstance(item, str)}


def _apply_goal_adaptation(
    base_stages: list[str],
    profile: Mapping[str, Any],
    goal: Mapping[str, Any] | None,
) -> list[str]:
    """Expand or contract stages fail-closed from adaptive_loop_policy and approval_policy."""
    adapted = list(base_stages)
    approval = evaluate_approval_policy(profile, goal)
    if approval["required"]:
        _insert_stage_canonically(adapted, "human_approval_gate")

    if not isinstance(goal, Mapping) or not goal:
        return adapted

    policy = profile.get("adaptive_loop_policy")
    if not isinstance(policy, Mapping):
        return adapted

    allow_expansion = policy.get("allow_stage_expansion") is True
    allow_contraction = policy.get("allow_stage_contraction") is True
    allowed_optional = _string_set_or_default(policy.get("optional_stages"), set())
    contractible = _string_set_or_default(policy.get("contractible_stages"), set())

    if allow_expansion:
        _expand_stages_for_goal(adapted, goal, allowed_optional)
    if allow_contraction:
        adapted = _contract_stages_for_goal(
            adapted,
            goal,
            contractible,
            approval_required=bool(approval["required"]),
        )
    return adapted


def resolve_effective_max_iterations(
    profile: Mapping[str, Any],
    goal: Mapping[str, Any] | None = None,
) -> int:
    """Resolve bounded max_iterations honoring fail-closed adaptive_loop_policy scaling."""
    base_max = int(profile["max_iterations"])
    policy = profile.get("adaptive_loop_policy")
    if not isinstance(policy, Mapping) or policy.get("allow_iteration_scaling") is not True:
        return base_max

    min_iter = (
        int(policy["min_iterations"]) if _is_positive_int(policy.get("min_iterations")) else 1
    )
    max_cap = (
        max(base_max, int(policy["max_iterations_cap"]))
        if _is_positive_int(policy.get("max_iterations_cap"))
        else base_max
    )

    if not isinstance(goal, Mapping):
        return base_max

    override = goal.get("max_iterations_override")
    if isinstance(override, int) and not isinstance(override, bool) and override >= 1:
        return max(min_iter, min(override, max_cap))

    complexity = str(goal.get("complexity", "standard")).strip().lower()
    if complexity == "minimal":
        return max(min_iter, min(base_max, max(2, base_max // 2)))
    if complexity == "high_stakes":
        return max(min_iter, min(max_cap, max(base_max, max_cap)))
    return base_max


def _resolve_profile_default_topology(
    profile: Mapping[str, Any],
    loop_topologies_catalog_path: Path,
) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve a profile's default_loop_topology_id from ``catalogs/loop_topologies.json``."""
    raw_id = profile.get("default_loop_topology_id")
    if raw_id is None:
        return None, None
    if not isinstance(raw_id, str) or not raw_id.strip():
        return None, "invalid default_loop_topology_id on harness profile"
    topologies, load_errors = load_loop_topologies_catalog(loop_topologies_catalog_path)
    if load_errors:
        return None, f"loop_topologies catalog failed: {'; '.join(load_errors)}"
    return resolve_loop_topology(topologies, profile=profile)


def build_execution_sequence(
    profile: Mapping[str, Any],
    *,
    goal: Mapping[str, Any] | None = None,
    loop_topology: Mapping[str, Any] | None = None,
    loop_topologies_catalog_path: Path = LOOP_TOPOLOGIES_CATALOG_PATH,
) -> tuple[tuple[str, ...], str | None]:
    """Dynamically build, adapt for goal, and validate the ordered stage sequence."""
    if "execution_stages" in profile:
        return (
            (),
            "harness profile defines retired inline execution_stages; "
            "specify default_loop_topology_id referencing catalogs/loop_topologies.json",
        )

    effective_topology: Mapping[str, Any] | None = loop_topology
    if effective_topology is None:
        resolved, topo_err = _resolve_profile_default_topology(
            profile,
            loop_topologies_catalog_path,
        )
        if topo_err is not None:
            return (), topo_err
        effective_topology = resolved

    if isinstance(effective_topology, Mapping):
        raw_stages = effective_topology.get("execution_stages")
    else:
        raw_stages = _derive_default_stages(profile)

    validated_base, base_error = _validate_stage_sequence(raw_stages)
    if base_error is not None:
        return (), base_error
    adapted = _apply_goal_adaptation(
        list(validated_base),
        profile,
        goal,
    )
    return _validate_stage_sequence(adapted)


def _resolve_step_topology_and_sequence(
    profile: Mapping[str, Any],
    *,
    goal: Mapping[str, Any] | None,
    loop_topologies_catalog_path: Path,
    loop_topology_id: str | None,
) -> tuple[dict[str, Any] | None, tuple[str, ...], str | None]:
    """Resolve catalog loop topology and build the validated execution sequence."""
    if "execution_stages" in profile:
        return (
            None,
            (),
            "harness profile defines retired inline execution_stages; "
            "specify default_loop_topology_id referencing catalogs/loop_topologies.json",
        )

    topologies, topo_errors = load_loop_topologies_catalog(loop_topologies_catalog_path)
    if topo_errors:
        return None, (), f"loop_topologies catalog failed: {'; '.join(topo_errors)}"
    active_topology, topo_sel_error = resolve_loop_topology(
        topologies,
        explicit_topology_id=loop_topology_id,
        profile=profile,
        goal=goal,
    )
    if topo_sel_error is not None:
        return None, (), f"loop_topology selection failed: {topo_sel_error}"

    sequence, seq_error = build_execution_sequence(
        profile,
        goal=goal,
        loop_topology=active_topology,
        loop_topologies_catalog_path=loop_topologies_catalog_path,
    )
    if seq_error is not None:
        return active_topology, (), f"execution sequence failed: {seq_error}"
    return active_topology, sequence, None


def compute_step_reward(  # noqa: PLR0913
    profile: Mapping[str, Any],
    status: str,
    reason: str = "",
    *,
    gate_penalties: Sequence[float] = (),
    failure_penalties: Sequence[float] = (),
    resilience_penalties: Sequence[float] = (),
) -> float:
    """Compute a deterministic scalar reward incorporating catalog gate/failure weights."""
    rl_tuning = profile.get("rl_tuning")
    weights = dict(DEFAULT_REWARD_WEIGHTS)
    if isinstance(rl_tuning, Mapping) and isinstance(rl_tuning.get("reward_weights"), Mapping):
        for key, value in rl_tuning["reward_weights"].items():
            if isinstance(value, int | float) and not isinstance(value, bool):
                weights[str(key)] = float(value)

    step_cost = weights.get("iteration_cost_penalty", -0.05)
    gate_scale = max(0.0, weights.get("gate_penalty_scale", 1.0))
    catalog_adjustment = (
        gate_scale * sum(min(0.0, float(weight)) for weight in gate_penalties)
        + sum(min(0.0, float(weight)) for weight in failure_penalties)
        + sum(min(0.0, float(weight)) for weight in resilience_penalties)
    )
    if status in {"committed", "reviewed"}:
        base = weights.get("gate_pass_bonus", 1.0) + step_cost
    elif "human_approval_required" in reason:
        base = weights.get("escalation_penalty", -0.5) + step_cost
    else:
        base = weights.get("block_penalty", -1.0) + step_cost
    return round(base + catalog_adjustment, 4)


def load_state(ledger_path: Path | None = None) -> dict[str, Any]:
    """Reconstruct active state solely from the local Ledger file.

    Creates a minimal valid state when the file is absent on disk.
    """
    target_path = ledger_path or LEDGER_PATH
    if not target_path.exists():
        return {
            "phase": "INIT",
            "open_questions": [],
            "artifacts": [],
            "attempt_counts": {},
            "audit_log": [],
        }
    with target_path.open(encoding="utf-8") as f:
        return json.load(f)


def _merge_open_questions(state: Mapping[str, Any], delta: Mapping[str, Any]) -> list[str] | None:
    """Merge open_questions_added and open_questions_resolved onto Ledger open_questions."""
    raw_existing = state.get("open_questions", [])
    if not isinstance(raw_existing, list):
        return None
    questions = [str(item) for item in raw_existing]
    resolved = delta.get("open_questions_resolved")
    if isinstance(resolved, list):
        resolved_set = {str(item) for item in resolved}
        questions = [item for item in questions if item not in resolved_set]
    added = delta.get("open_questions_added")
    if isinstance(added, list):
        for item in added:
            text = str(item)
            if text not in questions:
                questions.append(text)
    return questions


def _build_candidate_ledger(  # noqa: PLR0913
    state: Mapping[str, Any],
    delta: Any,
    *,
    step_name: str,
    attempts_increment: int = 1,
    roadblocks: Sequence[Mapping[str, Any]] = (),
    roadblock_policy: Mapping[str, Any] | None = None,
    roadblock_log_ref: str | None = None,
) -> dict[str, Any] | None:
    """Build the next Ledger snapshot with durable attempt_counts and selectable roadblocks."""
    if not isinstance(delta, dict) or "phase_delta" not in delta:
        return None
    artifacts = state.get("artifacts", [])
    added = delta.get("artifacts_added", [])
    audit_log = state.get("audit_log", [])
    raw_attempts = state.get("attempt_counts", {})
    if not all(isinstance(val, list) for val in (artifacts, added, audit_log)):
        return None
    if not isinstance(raw_attempts, dict):
        return None

    questions = _merge_open_questions(state, delta)
    if questions is None:
        return None

    attempt_counts = dict(raw_attempts)
    previous = attempt_counts.get(step_name, 0)
    if isinstance(previous, int) and not isinstance(previous, bool) and previous >= 0:
        attempt_counts[step_name] = previous + max(1, attempts_increment)

    candidate: dict[str, Any] = {
        **state,
        "phase": delta["phase_delta"],
        "open_questions": questions,
        "artifacts": artifacts + added,
        "attempt_counts": attempt_counts,
        "audit_log": audit_log + [delta],
    }
    effective_policy = (
        roadblock_policy
        if isinstance(roadblock_policy, Mapping)
        else {"mode": "ledger_embedded", "max_ledger_entries": MAX_LEDGER_ROADBLOCKS}
    )
    return apply_roadblock_persistence_to_ledger(
        candidate,
        roadblocks,
        policy=effective_policy,
        log_ref=roadblock_log_ref,
    )


def _default_skill_loader(skill_name: str) -> str:
    """Load and validate a disk skill summary using the default skills directory."""
    return load_skill_summary(skill_name)


def _resolve_step_handler(handler: StepHandler | None) -> StepHandler:
    """Return the caller-supplied step handler or fall back to init_handler."""
    return init_handler if handler is None else handler


def _record_gate_outcome(ctx: _StepContext, outcome: GateEvaluationResult) -> None:
    """Record gate warnings, RL penalty weights, failure links, and retry metadata on ctx."""
    ctx.gate_warnings.extend(outcome.warnings)
    ctx.gate_penalties.extend(outcome.gate_penalties)
    ctx.failure_penalties.extend(outcome.failure_penalties)
    for fid in outcome.failure_ids:
        if fid not in ctx.failure_ids:
            ctx.failure_ids.append(fid)
    ctx.last_gate_id = outcome.gate_id
    ctx.last_failure_id = outcome.failure_ids[0] if outcome.failure_ids else None
    ctx.last_retryable = outcome.retryable
    ctx.last_failure_policy_id = outcome.resilience_policy_id


def _capture_roadblock(  # noqa: PLR0913
    ctx: _StepContext,
    *,
    source: str,
    stage: str,
    summary: str,
    gate_id: str | None = None,
    failure_id: str | None = None,
) -> dict[str, Any]:
    """Create, deduplicate, persist per catalog mode, and emit a schema-valid roadblock_record."""
    probe = build_roadblock_record(
        source=source,
        harness_id=str(ctx.profile["harness_id"]),
        step_name=ctx.step_name,
        stage=stage,
        summary=summary,
        gate_id=gate_id,
        failure_id=failure_id,
        attempt_count=ctx.attempts,
        attempted_models=ctx.attempted_models,
        pacing_mode=ctx.active_pacing_mode,
        usage_update_mode=str(ctx.active_usage_update_policy.get("mode", "none")),
        total_tokens=ctx.input_tokens + ctx.output_tokens,
    )
    rb_id = str(probe["roadblock_id"])
    next_count = ctx.roadblock_counts.get(rb_id, 0) + 1
    ctx.roadblock_counts[rb_id] = next_count
    record = {**probe, "occurrence_count": next_count}
    ctx.roadblocks = [item for item in ctx.roadblocks if item.get("roadblock_id") != rb_id]
    ctx.roadblocks.append(record)
    mode = str(ctx.roadblock_policy.get("mode", "ledger_embedded"))
    if (
        mode in {"companion_jsonl", "dual_ledger_and_jsonl"}
        and ctx.resolved_roadblock_log_path is not None
    ):
        append_roadblock_to_jsonl(ctx.resolved_roadblock_log_path, record)
    if ctx.roadblock_callback is not None:
        ctx.roadblock_callback(record)
    return record


def _emit_step_trajectory(
    ctx: _StepContext,
    *,
    status: str,
    reward_signal: float,
    phase_after: str | None,
) -> dict[str, Any]:
    """Build and emit a schema-valid rl_trajectory_record for passing or blocked steps."""
    phase_before = (
        str(ctx.state["phase"])
        if isinstance(ctx.state, Mapping) and isinstance(ctx.state.get("phase"), str)
        else None
    )
    elapsed_ms = max(0, int((time.monotonic() - ctx.started_monotonic) * 1000))
    routing = ctx.routing_decision if isinstance(ctx.routing_decision, Mapping) else {}
    input_fmt_id = (
        str(ctx.active_input_format["format_id"])
        if isinstance(ctx.active_input_format, Mapping)
        and isinstance(ctx.active_input_format.get("format_id"), str)
        else None
    )
    loop_topo_id = (
        str(ctx.active_loop_topology["topology_id"])
        if isinstance(ctx.active_loop_topology, Mapping)
        and isinstance(ctx.active_loop_topology.get("topology_id"), str)
        else None
    )
    effective_cost = (
        ctx.observed_cost_usd
        if ctx.observed_cost_usd > 0
        else float(routing.get("estimated_cost_usd", 0.0))
    )
    selected_model = ctx.observed_model_id or routing.get("selected_model_id")
    selected_tier = ctx.observed_delegation_tier or routing.get("selected_delegation_tier")
    event = build_trajectory_record(
        profile=ctx.profile,
        step_name=ctx.step_name,
        phase_before=phase_before,
        phase_after=phase_after,
        status=status,
        reward_signal=reward_signal,
        goal=ctx.goal,
        stages_executed=ctx.executed_stages,
        failure_ids=ctx.failure_ids,
        latency_ms=elapsed_ms,
        episode_id=ctx.episode_id,
        step_index=ctx.step_index,
        router_id=routing.get("router_id"),
        selected_model_id=selected_model,
        selected_delegation_tier=selected_tier,
        propensity_score=routing.get("propensity_score"),
        estimated_cost_usd=effective_cost,
        input_format_id=input_fmt_id,
        loop_topology_id=loop_topo_id,
        roadblock_persistence_mode=str(ctx.roadblock_policy.get("mode", "ledger_embedded")),
        shadow_evaluation=routing.get("shadow_evaluation"),
        redact_pii=ctx.telemetry_redact_pii,
        input_tokens=ctx.input_tokens,
        output_tokens=ctx.output_tokens,
        attempt_count=ctx.attempts,
        attempted_models=ctx.attempted_models,
        pacing_mode=ctx.active_pacing_mode,
        sleep_applied_ms=ctx.sleep_applied_ms,
        usage_update_mode=str(ctx.active_usage_update_policy.get("mode", "none")),
        usage_updates_applied=ctx.usage_updates_applied,
    )
    redaction_hits = verify_telemetry_redaction(event, check_pii=ctx.telemetry_redact_pii)
    if redaction_hits:
        ctx.gate_warnings.append(f"telemetry redaction guard blocked export: {redaction_hits}")
        return event
    ctx.telemetry_events.append(event)
    if ctx.telemetry_callback is not None:
        ctx.telemetry_callback(event)
    return event


def _stage_load_state(ctx: _StepContext) -> str | None:
    """Load active Ledger state from disk when the caller omitted an in-memory snapshot."""
    if ctx.state is None:
        ctx.state = load_state(ctx.target_path)
    return None


def _enforce_required_model_slot(ctx: _StepContext, decision: Mapping[str, Any]) -> str | None:
    """Fail closed with catalog failure metadata and guidance when a model slot is required."""
    require_model = ctx.require_model_slot or (
        isinstance(ctx.goal, Mapping) and ctx.goal.get("require_model_slot") is True
    )
    if not require_model or decision.get("selected_model_id") is not None:
        return None
    availability = str(decision.get("availability_status", "no_eligible_slots"))
    fid = "rate_limit_exceeded" if availability == "quota_exhausted" else "model_unavailable"
    meta = lookup_failure_metadata(fid, ctx.failures_catalog_path)
    if fid not in ctx.failure_ids:
        ctx.failure_ids.append(fid)
    if meta["rl_penalty"] is not None:
        ctx.failure_penalties.append(float(meta["rl_penalty"]))
    ctx.last_failure_id = fid
    ctx.last_retryable = False
    ctx.last_failure_policy_id = meta["resilience_policy_id"]
    raw_guidance = decision.get("user_guidance")
    if isinstance(raw_guidance, str) and raw_guidance.strip():
        ctx.user_guidance = raw_guidance.strip()
    return f"no eligible model slot available ({availability})"


def _clone_initial_usage_snapshot(
    usage_snapshot: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Create an isolated copy of caller ``usage_snapshot`` so caller dicts stay immutable."""
    if not isinstance(usage_snapshot, Mapping):
        return None
    raw_models = usage_snapshot.get("models")
    models_copy = (
        [dict(item) for item in raw_models if isinstance(item, Mapping)]
        if isinstance(raw_models, list)
        else []
    )
    return {**usage_snapshot, "models": models_copy}


def _evaluate_step_routing(ctx: _StepContext) -> str | None:
    """Evaluate catalog routing against ``ctx.working_usage_snapshot`` and update ctx."""
    allowed_statuses = ("active", "planned") if ctx.allow_planned_models else ("active",)
    shadow_statuses = (
        ("active", "planned")
        if (
            ctx.allow_planned_models
            or ctx.shadow_router_id is not None
            or ctx.working_usage_snapshot is not None
        )
        else ("active",)
    )
    decision, route_err = route_from_catalogs(
        models_catalog_path=ctx.models_catalog_path,
        routers_catalog_path=ctx.routers_catalog_path,
        router_id=ctx.router_id,
        shadow_router_id=ctx.shadow_router_id,
        goal=ctx.goal,
        usage_snapshot=ctx.working_usage_snapshot,
        harness_profile=ctx.profile,
        estimated_input_tokens=estimate_token_count(ctx.context),
        allowed_model_statuses=allowed_statuses,
        shadow_allowed_statuses=shadow_statuses,
    )
    if route_err is not None or decision is None:
        return f"routing failed: {route_err}"
    ctx.routing_decision = decision
    return None


def _stage_project_context(ctx: _StepContext) -> str | None:
    """Resolve step skills, project pure Ledger slice from input_formats, and evaluate routing."""
    if ctx.state is None:
        return "projection failed: state unavailable"
    ctx.active_skills = (
        resolve_step_skills(ctx.step_name, harness_id=str(ctx.profile["harness_id"]))
        if ctx.skill_names is None
        else tuple(ctx.skill_names)
    )
    loader: SkillLoader = _default_skill_loader if ctx.skill_loader is None else ctx.skill_loader
    try:
        ctx.projected = project_ledger_slice(
            ctx.state,
            ctx.step_name,
            skill_names=ctx.active_skills,
            skill_loader=loader,
            input_format=ctx.active_input_format,
            retry_context=ctx.retry_context,
            redactor=redact_sensitive_text,
        )
    except (FileNotFoundError, ValueError) as exc:
        return f"skill contract failed: {exc}"
    ctx.context = render_projected_prompt(ctx.projected)

    route_err = _evaluate_step_routing(ctx)
    if route_err is not None or ctx.routing_decision is None:
        return route_err or "routing failed"
    return _enforce_required_model_slot(ctx, ctx.routing_decision)


def _stage_pre_call_gates(ctx: _StepContext) -> str | None:
    """Run locked core invariants plus active pre_call catalog gates and failure safeguards."""
    if ctx.projected is None:
        return "pre-call gates failed: projected payload unavailable"
    outcome = evaluate_pre_call_catalog_gates(
        ctx.projected,
        ctx.context,
        harness_id=str(ctx.profile["harness_id"]),
        gates_path=ctx.gates_catalog_path,
        failures_path=ctx.failures_catalog_path,
        base_dir=ctx.base_dir,
    )
    _record_gate_outcome(ctx, outcome)
    return outcome.reason if outcome.blocked else None


def _record_attempted_models(ctx: _StepContext, raw_attempted: Any) -> None:
    """Collect deduplicated attempted model slot IDs from handler metrics or exceptions."""
    if not isinstance(raw_attempted, Sequence) or isinstance(raw_attempted, str | bytes):
        return
    for slot in raw_attempted:
        cleaned = str(slot).strip()
        if cleaned and cleaned not in ctx.attempted_models:
            ctx.attempted_models.append(cleaned)


def _record_failed_attempt_records(ctx: _StepContext, records: Any) -> bool:
    """Collect failed per-slot attempt dicts for policy-controlled usage_snapshot updates."""
    if not isinstance(records, Sequence) or isinstance(records, str | bytes):
        return False
    added = False
    for rec in records:
        if not isinstance(rec, Mapping):
            continue
        if str(rec.get("status", "")).strip() != "failed":
            continue
        model_id = str(rec.get("model_id", "")).strip()
        failure_id = str(rec.get("failure_id", "")).strip()
        if model_id and failure_id:
            ctx.pending_failed_attempts.append(
                {
                    "model_id": model_id,
                    "failure_id": failure_id,
                    "retry_after_seconds": rec.get("retry_after_seconds"),
                }
            )
            added = True
    return added


def _record_invocation_metrics(ctx: _StepContext, active_handler: StepHandler) -> bool:
    """Read optional duck-typed ``last_invocation_metrics`` from a completed handler call."""
    metrics = getattr(active_handler, "last_invocation_metrics", None)
    if not isinstance(metrics, Mapping):
        return False
    in_tok = metrics.get("input_tokens")
    out_tok = metrics.get("output_tokens")
    cost = metrics.get("estimated_cost_usd")
    if isinstance(in_tok, int) and not isinstance(in_tok, bool) and in_tok >= 0:
        ctx.input_tokens += in_tok
    if isinstance(out_tok, int) and not isinstance(out_tok, bool) and out_tok >= 0:
        ctx.output_tokens += out_tok
    if isinstance(cost, int | float) and not isinstance(cost, bool) and float(cost) >= 0:
        ctx.observed_cost_usd = round(ctx.observed_cost_usd + float(cost), 8)
    raw_model = metrics.get("model_id")
    if isinstance(raw_model, str) and raw_model.strip():
        ctx.observed_model_id = raw_model.strip()
    raw_tier = metrics.get("delegation_tier")
    if isinstance(raw_tier, str) and raw_tier.strip():
        ctx.observed_delegation_tier = raw_tier.strip()
    _record_attempted_models(ctx, metrics.get("attempted_models", ()))
    return _record_failed_attempt_records(ctx, metrics.get("attempt_records", ()))


def _record_exception_failed_attempts(
    ctx: _StepContext,
    exc: Exception,
    failure_id: str,
) -> None:
    """Record failed-slot attempt metadata from a transport exception when handler lacked it."""
    if _record_failed_attempt_records(ctx, getattr(exc, "attempt_records", ())):
        return
    exc_model = str(getattr(exc, "model_id", "") or "").strip()
    if not exc_model and isinstance(ctx.routing_decision, Mapping):
        exc_model = str(ctx.routing_decision.get("selected_model_id") or "").strip()
    if exc_model:
        ctx.pending_failed_attempts.append(
            {
                "model_id": exc_model,
                "failure_id": failure_id,
                "retry_after_seconds": getattr(exc, "retry_after_seconds", None),
            }
        )


def _handle_invoke_exception(
    ctx: _StepContext,
    exc: Exception,
    active_handler: StepHandler,
) -> str:
    """Classify a handler/transport exception using catalog failure metadata without crashing."""
    raw_fid = getattr(exc, "failure_id", None)
    if isinstance(raw_fid, str) and raw_fid.strip():
        failure_id = raw_fid.strip()
    elif isinstance(exc, TimeoutError):
        failure_id = "provider_timeout"
    else:
        failure_id = "model_unavailable"

    meta = lookup_failure_metadata(failure_id, ctx.failures_catalog_path)
    raw_retryable = getattr(exc, "retryable", None)
    retryable = (
        raw_retryable
        if isinstance(raw_retryable, bool)
        else (isinstance(exc, TimeoutError | ConnectionError | OSError) and bool(meta["retryable"]))
    )

    if failure_id not in ctx.failure_ids:
        ctx.failure_ids.append(failure_id)
    if meta["rl_penalty"] is not None:
        ctx.failure_penalties.append(float(meta["rl_penalty"]))
    ctx.last_gate_id = None
    ctx.last_failure_id = failure_id
    ctx.last_retryable = retryable
    ctx.last_failure_policy_id = meta["resilience_policy_id"]
    recorded_from_handler = _record_invocation_metrics(ctx, active_handler)
    _record_attempted_models(ctx, getattr(exc, "attempted_models", ()))
    if not recorded_from_handler:
        _record_exception_failed_attempts(ctx, exc, failure_id)

    raw_guidance = getattr(exc, "plain_english_guidance", None)
    if isinstance(raw_guidance, str) and raw_guidance.strip():
        ctx.user_guidance = redact_sensitive_text(raw_guidance.strip(), redact_pii=True)
    safe_msg = redact_sensitive_text(str(exc), redact_pii=True) or type(exc).__name__
    return f"handler invocation failed ({failure_id}): {safe_msg}"


def _stage_invoke_handler(ctx: _StepContext) -> str | None:
    """Invoke the pluggable step handler with only the projected Ledger slice."""
    if ctx.projected is None:
        return "handler invocation failed: projected payload unavailable"
    active_handler = _resolve_step_handler(ctx.handler)
    binder = getattr(active_handler, "bind_usage_snapshot", None)
    if callable(binder):
        usage_mode = str(ctx.active_usage_update_policy.get("mode", "none"))
        binder(ctx.working_usage_snapshot if usage_mode != "none" else None)
    route_binder = getattr(active_handler, "bind_routing_decision", None)
    if callable(route_binder):
        route_binder(ctx.routing_decision)

    payload_slice = dict(ctx.projected["ledger_slice"])
    if isinstance(ctx.projected.get("retry_context"), Mapping):
        payload_slice["retry_context"] = dict(ctx.projected["retry_context"])
    elif ctx.retry_context is not None:
        payload_slice["retry_context"] = dict(ctx.retry_context)
    try:
        ctx.delta = active_handler(payload_slice)
    except (TimeoutError, ConnectionError) as exc:
        return _handle_invoke_exception(ctx, exc, active_handler)
    except Exception as exc:  # noqa: BLE001
        raw_fid = getattr(exc, "failure_id", None)
        if isinstance(raw_fid, str) and raw_fid.strip():
            return _handle_invoke_exception(ctx, exc, active_handler)
        raise
    _record_invocation_metrics(ctx, active_handler)
    return None


def _stage_adversarial_review(ctx: _StepContext) -> str | None:
    """Run optional disagreeable-harness adversarial challenge ahead of post-call commit."""
    review_input: dict[str, Any] = {
        "harness_id": ctx.profile["harness_id"],
        "step_name": ctx.step_name,
        "delta": ctx.delta,
        "goal": dict(ctx.goal) if isinstance(ctx.goal, Mapping) else {},
    }
    if ctx.adversarial_reviewer is None:
        ctx.adversarial_outcome = {
            "status": "passed",
            "challenge": "deterministic baseline adversarial check passed",
        }
        return None

    outcome = ctx.adversarial_reviewer(review_input)
    if isinstance(outcome, bool):
        ctx.adversarial_outcome = {"status": "passed" if outcome else "challenged"}
        if outcome:
            return None
        reason = "adversarial_review failed: challenge rejected candidate delta"
    elif isinstance(outcome, Mapping):
        ctx.adversarial_outcome = dict(outcome)
        if outcome.get("approved") is False or outcome.get("status") == "blocked":
            detail = str(outcome.get("reason", "challenge rejected candidate delta"))
            reason = f"adversarial_review failed: {detail}"
        else:
            return None
    else:
        reason = "adversarial_review failed: invalid reviewer response"

    ctx.last_gate_id = "disagreeable_harness_check"
    ctx.last_failure_id = "hallucination"
    if "hallucination" not in ctx.failure_ids:
        ctx.failure_ids.append("hallucination")
    ctx.last_retryable = True
    ctx.last_failure_policy_id = "adversarial_disagreement_escalation"
    return reason


def _capture_delta_disagreements(ctx: _StepContext) -> None:
    """Capture structured disagreement_flags emitted on a passing delta into roadblocks."""
    if not isinstance(ctx.delta, Mapping):
        return
    flags = ctx.delta.get("disagreement_flags")
    if not isinstance(flags, list) or not flags:
        return
    for flag in flags:
        if not isinstance(flag, Mapping):
            continue
        summary = str(flag.get("summary", "Surfaced step disagreement.")).strip()
        flag_source = str(flag.get("source", "adversarial_review")).strip()
        _capture_roadblock(
            ctx,
            source=flag_source,
            stage="post_call_gates",
            summary=summary,
        )
    if ctx.new_state is not None:
        log_ref = (
            str(ctx.resolved_roadblock_log_path)
            if ctx.resolved_roadblock_log_path is not None
            else None
        )
        ctx.new_state = apply_roadblock_persistence_to_ledger(
            ctx.new_state,
            ctx.roadblocks,
            policy=ctx.roadblock_policy,
            log_ref=log_ref,
        )


def _stage_post_call_gates(ctx: _StepContext) -> str | None:
    """Validate candidate delta, dynamic post_call catalog gates, failures, and Ledger state."""
    if ctx.state is None:
        return "post-call gates failed: state unavailable"
    log_ref = (
        str(ctx.resolved_roadblock_log_path)
        if ctx.resolved_roadblock_log_path is not None
        else None
    )
    ctx.new_state = _build_candidate_ledger(
        ctx.state,
        ctx.delta,
        step_name=ctx.step_name,
        attempts_increment=ctx.attempts,
        roadblocks=ctx.roadblocks,
        roadblock_policy=ctx.roadblock_policy,
        roadblock_log_ref=log_ref,
    )
    outcome = evaluate_post_call_catalog_gates(
        ctx.delta,
        ctx.new_state,
        harness_id=str(ctx.profile["harness_id"]),
        gates_path=ctx.gates_catalog_path,
        failures_path=ctx.failures_catalog_path,
        base_dir=ctx.base_dir,
    )
    _record_gate_outcome(ctx, outcome)
    if outcome.blocked or ctx.new_state is None:
        return outcome.reason or "ledger validation failed"

    _capture_delta_disagreements(ctx)
    ledger_errors = validate_ledger_state(ctx.new_state)
    if ledger_errors:
        return f"ledger validation failed: {ledger_errors}"
    return None


def _stage_gate_ratchet_review(ctx: _StepContext) -> str | None:
    """Validate an optional gate-ratchet review record for model-crossed gaps."""
    if ctx.ratchet_record is None:
        ctx.ratchet_outcome = {"status": "skipped", "promote": False, "errors": []}
        return None
    outcome = evaluate_gate_ratchet(ctx.ratchet_record)
    ctx.ratchet_outcome = outcome
    if outcome["status"] != "accepted":
        ctx.last_gate_id = "gate_ratchet_check"
        return f"gate_ratchet_review failed: {outcome['errors']}"
    return None


def _stage_human_approval_gate(ctx: _StepContext) -> str | None:
    """Require explicit human approval ahead of committing under catalog approval_policy."""
    if ctx.approval_callback is None:
        return "human_approval_required: explicit approval callback required ahead of commit"
    approval_payload: dict[str, Any] = {
        "harness_id": ctx.profile["harness_id"],
        "step_name": ctx.step_name,
        "delta": ctx.delta,
        "candidate_state": ctx.new_state,
        "approval_mode": ctx.approval_decision.get("mode"),
        "approver_role": ctx.approval_decision.get("approver_role"),
        "matched_triggers": list(ctx.approval_decision.get("matched_triggers", [])),
    }
    if not bool(ctx.approval_callback(approval_payload)):
        return "human_approval_required: approval declined"
    return None


def _stage_commit_state(ctx: _StepContext) -> str | None:
    """Persist validated Ledger state atomically via temporary file replacement."""
    if ctx.new_state is None:
        return "commit failed: candidate state unavailable"
    ctx.target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = ctx.target_path.with_suffix(f"{ctx.target_path.suffix}.tmp")
    tmp_path.write_text(json.dumps(ctx.new_state, indent=2), encoding="utf-8")
    tmp_path.replace(ctx.target_path)
    ctx.committed = True
    return None


def _stage_emit_telemetry(ctx: _StepContext) -> str | None:
    """Emit a compact schema-valid RL trajectory telemetry event."""
    _finalize_usage_snapshot(ctx, succeeded=True)
    status = "committed" if ctx.committed else "reviewed"
    reward = compute_step_reward(
        ctx.profile,
        status,
        gate_penalties=ctx.gate_penalties,
        failure_penalties=ctx.failure_penalties,
        resilience_penalties=ctx.resilience_penalties,
    )
    phase_after = (
        str(ctx.new_state["phase"])
        if isinstance(ctx.new_state, Mapping) and isinstance(ctx.new_state.get("phase"), str)
        else None
    )
    _emit_step_trajectory(ctx, status=status, reward_signal=reward, phase_after=phase_after)
    return None


STAGE_HANDLERS: dict[str, Callable[[_StepContext], str | None]] = {
    "load_state": _stage_load_state,
    "project_context": _stage_project_context,
    "pre_call_gates": _stage_pre_call_gates,
    "invoke_handler": _stage_invoke_handler,
    "adversarial_review": _stage_adversarial_review,
    "post_call_gates": _stage_post_call_gates,
    "gate_ratchet_review": _stage_gate_ratchet_review,
    "human_approval_gate": _stage_human_approval_gate,
    "commit_state": _stage_commit_state,
    "emit_telemetry": _stage_emit_telemetry,
}


def _sync_policy_modes(ctx: _StepContext, policy: Mapping[str, Any]) -> None:
    """Synchronize active pacing_mode and usage_update_policy from resolved resilience policy."""
    resolved_pacing, pacing_err = resolve_pacing_mode(
        policy,
        goal=ctx.goal,
        explicit_mode=ctx.pacing_mode,
    )
    if pacing_err is None and resolved_pacing is not None:
        ctx.active_pacing_mode = resolved_pacing
    resolved_usage, usage_err = resolve_usage_update_policy(
        policy,
        goal=ctx.goal,
        explicit_mode=ctx.usage_update_mode,
    )
    if usage_err is None and resolved_usage is not None:
        ctx.active_usage_update_policy = resolved_usage


def _should_mutate_usage_snapshot(ctx: _StepContext) -> bool:
    """Return True when live usage_snapshot updates are active for this step."""
    mode = str(ctx.active_usage_update_policy.get("mode", "none"))
    if mode == "none":
        return False
    explicit_goal_mode = (
        isinstance(ctx.goal, Mapping)
        and isinstance(ctx.goal.get("usage_update_mode"), str)
        and bool(str(ctx.goal.get("usage_update_mode")).strip())
    )
    return (
        ctx.working_usage_snapshot is not None
        or ctx.usage_update_mode is not None
        or explicit_goal_mode
    )


def _apply_pending_usage_updates(ctx: _StepContext) -> None:
    """Apply buffered failed-attempt slot health/cooldown updates per active usage policy."""
    if not _should_mutate_usage_snapshot(ctx):
        ctx.pending_failed_attempts.clear()
        return
    for attempt in ctx.pending_failed_attempts:
        updated, changed = apply_usage_snapshot_update(
            ctx.working_usage_snapshot,
            model_id=str(attempt["model_id"]),
            failure_id=str(attempt["failure_id"]),
            usage_update_policy=ctx.active_usage_update_policy,
            retry_after_seconds=attempt.get("retry_after_seconds"),
        )
        if changed:
            ctx.working_usage_snapshot = updated
            ctx.usage_updates_applied += 1
    ctx.pending_failed_attempts.clear()


def _finalize_usage_snapshot(ctx: _StepContext, *, succeeded: bool) -> None:
    """Finalize live usage_snapshot updates and optional caller propagation once per step."""
    if ctx.usage_finalized:
        return
    ctx.usage_finalized = True
    _apply_pending_usage_updates(ctx)
    mode = str(ctx.active_usage_update_policy.get("mode", "none"))
    if succeeded and _should_mutate_usage_snapshot(ctx):
        routing = ctx.routing_decision if isinstance(ctx.routing_decision, Mapping) else {}
        target_model = ctx.observed_model_id or routing.get("selected_model_id")
        if isinstance(target_model, str) and target_model.strip():
            updated, changed = apply_usage_snapshot_update(
                ctx.working_usage_snapshot,
                model_id=target_model.strip(),
                failure_id=None,
                usage_update_policy=ctx.active_usage_update_policy,
                input_tokens=ctx.input_tokens,
                output_tokens=ctx.output_tokens,
                cost_usd=ctx.observed_cost_usd,
            )
            if changed:
                ctx.working_usage_snapshot = updated
                ctx.usage_updates_applied += 1
    if (
        mode == "propagate_to_caller"
        and ctx.working_usage_snapshot is not None
        and ctx.usage_snapshot_callback is not None
    ):
        ctx.usage_snapshot_callback(dict(ctx.working_usage_snapshot))


def _prepare_retry_context(
    ctx: _StepContext,
    policy: Mapping[str, Any],
    stage_error: str,
    retry_attempt: int,
) -> None:
    """Prepare bounded retry context, pacing, usage updates, and retry slice for next attempt."""
    ctx.attempts = retry_attempt + 1
    _sync_policy_modes(ctx, policy)
    delay_ms = compute_backoff_ms(policy, retry_attempt)
    ctx.backoff_schedule_ms.append(delay_ms)
    ctx.sleep_applied_ms += apply_retry_pacing(
        delay_ms,
        pacing_mode=ctx.active_pacing_mode,
        sleep_fn=ctx.sleep_fn,
    )
    _apply_pending_usage_updates(ctx)
    if (
        str(ctx.active_usage_update_policy.get("mode", "none")) != "none"
        and ctx.working_usage_snapshot is not None
    ):
        _evaluate_step_routing(ctx)

    if policy.get("inject_error_trace", True) is True:
        ctx.retry_context = {
            "attempt": ctx.attempts,
            "previous_error": stage_error,
            "failure_ids": list(dict.fromkeys(ctx.failure_ids)),
            "input_format_id": policy.get("retry_input_format_id"),
            "retry_policy_id": ctx.active_resilience_policy_id,
        }
    else:
        ctx.retry_context = None

    retry_format, _err = resolve_input_format(
        ctx.input_formats,
        explicit_format_id=ctx.input_format_id,
        profile=ctx.profile,
        goal=ctx.goal,
        retry_policy=policy,
        is_retry=True,
    )
    should_reproject = ctx.state is not None and (
        policy.get("expand_context_on_retry") is True
        or (isinstance(retry_format, Mapping) and bool(retry_format.get("include_retry_context")))
    )
    if should_reproject and ctx.state is not None:
        ctx.active_input_format = retry_format
        loader: SkillLoader = (
            _default_skill_loader if ctx.skill_loader is None else ctx.skill_loader
        )
        ctx.projected = project_ledger_slice(
            ctx.state,
            ctx.step_name,
            skill_names=ctx.active_skills,
            skill_loader=loader,
            input_format=retry_format,
            retry_context=ctx.retry_context,
            redactor=redact_sensitive_text,
        )
        ctx.context = render_projected_prompt(ctx.projected)

    ctx.last_gate_id = None
    ctx.last_failure_id = None
    ctx.last_retryable = False
    ctx.last_failure_policy_id = None


def _attach_catalog_response_metadata(
    payload: dict[str, Any],
    ctx: _StepContext,
) -> dict[str, Any]:
    """Attach optional warnings, routing, pacing, usage, token, and roadblock metadata."""
    if ctx.backoff_schedule_ms:
        payload["backoff_schedule_ms"] = list(ctx.backoff_schedule_ms)
    if ctx.gate_warnings:
        payload["gate_warnings"] = list(ctx.gate_warnings)
    if ctx.routing_decision is not None:
        payload["routing_decision"] = dict(ctx.routing_decision)
    if isinstance(ctx.active_input_format, Mapping):
        payload["input_format_id"] = ctx.active_input_format.get("format_id")
    if isinstance(ctx.active_loop_topology, Mapping):
        payload["loop_topology_id"] = ctx.active_loop_topology.get("topology_id")
    if ctx.attempted_models and "attempted_models" not in payload:
        payload["attempted_models"] = list(ctx.attempted_models)
    payload["roadblock_persistence_mode"] = str(ctx.roadblock_policy.get("mode", "ledger_embedded"))
    payload["pacing_mode"] = ctx.active_pacing_mode
    payload["sleep_applied_ms"] = ctx.sleep_applied_ms
    usage_mode = str(ctx.active_usage_update_policy.get("mode", "none"))
    payload["usage_update_mode"] = usage_mode
    payload["usage_updates_applied"] = ctx.usage_updates_applied
    payload["token_usage"] = {
        "input_tokens": ctx.input_tokens,
        "output_tokens": ctx.output_tokens,
        "total_tokens": ctx.input_tokens + ctx.output_tokens,
    }
    if usage_mode == "propagate_to_caller" and ctx.working_usage_snapshot is not None:
        payload["updated_usage_snapshot"] = dict(ctx.working_usage_snapshot)
    return payload


def _build_blocked_step_response(ctx: _StepContext, stage_error: str) -> dict[str, Any]:
    """Build a uniform blocked step result and emit its schema-valid RL trajectory record."""
    _finalize_usage_snapshot(ctx, succeeded=False)
    reward = compute_step_reward(
        ctx.profile,
        "blocked",
        stage_error,
        gate_penalties=ctx.gate_penalties,
        failure_penalties=ctx.failure_penalties,
        resilience_penalties=ctx.resilience_penalties,
    )
    _emit_step_trajectory(ctx, status="blocked", reward_signal=reward, phase_after=None)
    blocked: dict[str, Any] = {
        "status": "blocked",
        "reason": stage_error,
        "harness_id": ctx.profile["harness_id"],
        "stages_executed": list(ctx.executed_stages),
        "reward_signal": reward,
        "attempts": ctx.attempts,
        "failure_ids": list(dict.fromkeys(ctx.failure_ids)),
        "telemetry_events": list(ctx.telemetry_events),
    }
    if ctx.delta is not None:
        blocked["delta"] = ctx.delta
    if ctx.roadblocks:
        blocked["roadblock_record"] = ctx.roadblocks[-1]
        blocked["roadblocks"] = list(ctx.roadblocks)
    if ctx.circuit_breaker_tripped:
        blocked["circuit_breaker_tripped"] = True
    if ctx.active_resilience_policy_id is not None:
        blocked["resilience_policy_id"] = ctx.active_resilience_policy_id
    if ctx.attempted_models:
        blocked["attempted_models"] = list(ctx.attempted_models)
    blocked["user_guidance"] = build_plain_english_guidance(
        stage_error=stage_error,
        failure_ids=ctx.failure_ids,
        circuit_breaker_tripped=ctx.circuit_breaker_tripped,
        explicit_guidance=ctx.user_guidance,
        routing_decision=ctx.routing_decision,
    )
    return _attach_catalog_response_metadata(blocked, ctx)


def _build_success_step_response(ctx: _StepContext) -> dict[str, Any]:
    """Build a uniform passing step result and ensure RL trajectory emission."""
    _finalize_usage_snapshot(ctx, succeeded=True)
    final_status = "committed" if ctx.committed else "reviewed"
    reward = compute_step_reward(
        ctx.profile,
        final_status,
        gate_penalties=ctx.gate_penalties,
        failure_penalties=ctx.failure_penalties,
        resilience_penalties=ctx.resilience_penalties,
    )
    if not ctx.telemetry_events:
        phase_after = (
            str(ctx.new_state["phase"])
            if isinstance(ctx.new_state, Mapping) and isinstance(ctx.new_state.get("phase"), str)
            else None
        )
        _emit_step_trajectory(
            ctx, status=final_status, reward_signal=reward, phase_after=phase_after
        )
    result: dict[str, Any] = {
        "status": final_status,
        "state": ctx.new_state,
        "delta": ctx.delta,
        "path": str(ctx.target_path),
        "skills": list(ctx.active_skills),
        "harness_id": ctx.profile["harness_id"],
        "stages_executed": list(ctx.executed_stages),
        "reward_signal": reward,
        "attempts": ctx.attempts,
        "telemetry_events": list(ctx.telemetry_events),
    }
    if ctx.adversarial_outcome is not None:
        result["adversarial_outcome"] = ctx.adversarial_outcome
    if ctx.ratchet_outcome is not None:
        result["ratchet_outcome"] = ctx.ratchet_outcome
    if ctx.roadblocks:
        result["roadblocks"] = list(ctx.roadblocks)
    return _attach_catalog_response_metadata(result, ctx)


def _handle_stage_failure(
    ctx: _StepContext,
    stage_name: str,
    stage_error: str,
    resilience_policies: Mapping[str, Mapping[str, Any]],
    retry_tracker: dict[str, int],
) -> bool:
    """Capture roadblock, apply resilience policy, and return True when retrying."""
    policy = resolve_resilience_policy(
        ctx.profile,
        resilience_policies,
        explicit_policy_id=ctx.resilience_policy_id,
        failure_policy_id=ctx.last_failure_policy_id,
    )
    ctx.active_resilience_policy_id = str(policy.get("policy_id", "deterministic_gate_block"))
    _sync_policy_modes(ctx, policy)
    source = STAGE_TO_ROADBLOCK_SOURCE.get(stage_name, "post_call_gate")
    _capture_roadblock(
        ctx,
        source=source,
        stage=stage_name,
        summary=stage_error,
        gate_id=ctx.last_gate_id,
        failure_id=ctx.last_failure_id,
    )
    can_retry = should_retry_failure(
        policy,
        stage_name=stage_name,
        failure_ids=ctx.failure_ids,
        gate_id=ctx.last_gate_id,
        retryable=ctx.last_retryable,
    )
    if not can_retry:
        return False

    retry_tracker["consecutive_failures"] += 1
    threshold = max(1, int(policy.get("circuit_breaker_threshold", 1)))
    max_retries = max(0, int(policy.get("max_retries", 0)))
    raw_penalty = policy.get("rl_reward_penalty")
    if isinstance(raw_penalty, int | float) and not isinstance(raw_penalty, bool):
        ctx.resilience_penalties.append(min(0.0, float(raw_penalty)))

    if retry_tracker["consecutive_failures"] >= threshold:
        ctx.circuit_breaker_tripped = True
        if policy.get("emit_roadblock_on_trip", True) is True:
            _capture_roadblock(
                ctx,
                source="resilience_escalation",
                stage="resilience_circuit_breaker",
                summary=(
                    f"Circuit breaker tripped on {ctx.active_resilience_policy_id} "
                    f"after {retry_tracker['consecutive_failures']} consecutive failures: "
                    f"{stage_error}"
                ),
                gate_id=ctx.last_gate_id,
                failure_id=ctx.last_failure_id,
            )
        return False

    if retry_tracker["retries_used"] < max_retries:
        retry_tracker["retries_used"] += 1
        _prepare_retry_context(ctx, policy, stage_error, retry_tracker["retries_used"])
        return True
    return False


def _execute_stage_sequence(
    ctx: _StepContext,
    sequence: Sequence[str],
    resilience_policies: Mapping[str, Mapping[str, Any]],
) -> str | None:
    """Execute ``sequence`` with bounded resilience retries returning final error or None."""
    retry_tracker = {"retries_used": 0, "consecutive_failures": 0}
    retry_start = sequence.index("invoke_handler") if "invoke_handler" in sequence else 0
    idx = 0
    while idx < len(sequence):
        stage_name = sequence[idx]
        stage_error = STAGE_HANDLERS[stage_name](ctx)
        ctx.executed_stages.append(stage_name)
        if stage_error is None:
            idx += 1
            continue
        if _handle_stage_failure(ctx, stage_name, stage_error, resilience_policies, retry_tracker):
            idx = retry_start
            continue
        return stage_error
    return None


def _resolve_companion_log_path(
    target_path: Path,
    roadblock_policy: Mapping[str, Any],
    explicit_log_path: Path | None,
) -> Path:
    """Resolve companion JSONL roadblock log path relative to the Ledger directory."""
    if explicit_log_path is not None:
        return explicit_log_path
    raw = str(roadblock_policy.get("companion_log_path") or "roadblocks.jsonl")
    candidate = Path(raw)
    return candidate if candidate.is_absolute() else (target_path.parent / candidate)


def _load_resilience_and_modes(  # noqa: PLR0913
    profile: Mapping[str, Any],
    *,
    goal: Mapping[str, Any] | None,
    resilience_catalog_path: Path,
    resilience_policy_id: str | None,
    pacing_mode: str | None,
    usage_update_mode: str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Load resilience catalog and resolve pacing and usage-update policy modes fail-closed."""
    resilience_policies, res_errors = load_resilience_catalog(resilience_catalog_path)
    if res_errors:
        return None, f"resilience catalog failed: {'; '.join(res_errors)}"

    base_policy = resolve_resilience_policy(
        profile,
        resilience_policies,
        explicit_policy_id=resilience_policy_id,
    )
    active_pacing, pacing_err = resolve_pacing_mode(
        base_policy,
        goal=goal,
        explicit_mode=pacing_mode,
    )
    if pacing_err is not None or active_pacing is None:
        return None, f"pacing_mode selection failed: {pacing_err}"

    active_usage_policy, usage_err = resolve_usage_update_policy(
        base_policy,
        goal=goal,
        explicit_mode=usage_update_mode,
    )
    if usage_err is not None or active_usage_policy is None:
        return None, f"usage_update_mode selection failed: {usage_err}"

    return {
        "resilience_policies": resilience_policies,
        "active_pacing_mode": active_pacing,
        "active_usage_update_policy": active_usage_policy,
    }, None


def _load_step_catalog_policies(  # noqa: PLR0913
    profile: Mapping[str, Any],
    *,
    goal: Mapping[str, Any] | None,
    resilience_catalog_path: Path,
    resilience_policy_id: str | None,
    input_formats_catalog_path: Path,
    input_format_id: str | None,
    roadblock_persistence_mode: str | None,
    roadblock_log_path: Path | None,
    pacing_mode: str | None,
    usage_update_mode: str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Load resilience, pacing, usage-update, input_formats, and roadblock policies fail-closed."""
    res_bundle, res_err = _load_resilience_and_modes(
        profile,
        goal=goal,
        resilience_catalog_path=resilience_catalog_path,
        resilience_policy_id=resilience_policy_id,
        pacing_mode=pacing_mode,
        usage_update_mode=usage_update_mode,
    )
    if res_err is not None or res_bundle is None:
        return None, res_err

    input_formats, fmt_errors = load_input_formats_catalog(input_formats_catalog_path)
    if fmt_errors:
        return None, f"input_formats catalog failed: {'; '.join(fmt_errors)}"

    active_format, fmt_sel_error = resolve_input_format(
        input_formats,
        explicit_format_id=input_format_id,
        profile=profile,
        goal=goal,
    )
    if fmt_sel_error is not None:
        return None, f"input_format selection failed: {fmt_sel_error}"

    rb_policy, rb_error = resolve_roadblock_persistence_policy(
        profile,
        goal=goal,
        explicit_mode=roadblock_persistence_mode,
        explicit_log_path=roadblock_log_path,
    )
    if rb_error is not None or rb_policy is None:
        return None, f"roadblock persistence policy failed: {rb_error}"

    telemetry_catalog, _tel_errors = load_telemetry_catalog(TELEMETRY_CATALOG_PATH)
    return {
        **res_bundle,
        "input_formats": input_formats,
        "active_input_format": active_format,
        "roadblock_policy": rb_policy,
        "telemetry_redact_pii": resolve_telemetry_redact_pii(profile, telemetry_catalog),
    }, None


def run_step(  # noqa: PLR0913
    state: dict[str, Any] | None = None,
    step_name: str = "init",
    ledger_path: Path | None = None,
    skill_names: Sequence[str] | None = None,
    skill_loader: SkillLoader | None = None,
    handler: StepHandler | None = None,
    harness_id: str | None = None,
    harnesses_catalog_path: Path = HARNESSES_CATALOG_PATH,
    approval_callback: ApprovalCallback | None = None,
    goal: Mapping[str, Any] | None = None,
    adversarial_reviewer: AdversarialCallback | None = None,
    telemetry_callback: TelemetryCallback | None = None,
    ratchet_record: Mapping[str, Any] | None = None,
    gates_catalog_path: Path = GATES_CATALOG_PATH,
    failures_catalog_path: Path = FAILURES_CATALOG_PATH,
    resilience_catalog_path: Path = RESILIENCE_CATALOG_PATH,
    resilience_policy_id: str | None = None,
    roadblock_callback: RoadblockCallback | None = None,
    base_dir: Path = Path("."),
    episode_id: str | None = None,
    step_index: int | None = None,
    input_formats_catalog_path: Path = INPUT_FORMATS_CATALOG_PATH,
    input_format_id: str | None = None,
    models_catalog_path: Path = MODELS_CATALOG_PATH,
    routers_catalog_path: Path = ROUTERS_CATALOG_PATH,
    router_id: str | None = None,
    shadow_router_id: str | None = None,
    usage_snapshot: Mapping[str, Any] | None = None,
    roadblock_persistence_mode: str | None = None,
    roadblock_log_path: Path | None = None,
    allow_planned_models: bool = False,
    require_model_slot: bool = False,
    sleep_fn: SleepFn | None = None,
    pacing_mode: str | None = None,
    usage_update_mode: str | None = None,
    usage_snapshot_callback: UsageSnapshotCallback | None = None,
    loop_topologies_catalog_path: Path = LOOP_TOPOLOGIES_CATALOG_PATH,
    loop_topology_id: str | None = None,
) -> dict[str, Any]:
    """Execute one microstep through the adaptive stage sequence loaded from catalogs."""
    profile, profile_error = resolve_harness_profile(
        harness_id,
        catalog_path=harnesses_catalog_path,
    )
    if profile_error is not None or profile is None:
        return {
            "status": "blocked",
            "reason": f"harness profile failed: {profile_error}",
        }

    active_topology, sequence, seq_error = _resolve_step_topology_and_sequence(
        profile,
        goal=goal,
        loop_topologies_catalog_path=loop_topologies_catalog_path,
        loop_topology_id=loop_topology_id,
    )
    if seq_error is not None:
        return {
            "status": "blocked",
            "reason": seq_error,
            "harness_id": profile["harness_id"],
        }

    loaded, policy_error = _load_step_catalog_policies(
        profile,
        goal=goal,
        resilience_catalog_path=resilience_catalog_path,
        resilience_policy_id=resilience_policy_id,
        input_formats_catalog_path=input_formats_catalog_path,
        input_format_id=input_format_id,
        roadblock_persistence_mode=roadblock_persistence_mode,
        roadblock_log_path=roadblock_log_path,
        pacing_mode=pacing_mode,
        usage_update_mode=usage_update_mode,
    )
    if policy_error is not None or loaded is None:
        return {
            "status": "blocked",
            "reason": policy_error or "step policy load failed",
            "harness_id": profile["harness_id"],
        }

    target_path = ledger_path or LEDGER_PATH
    rb_policy = loaded["roadblock_policy"]
    ctx = _StepContext(
        target_path=target_path,
        step_name=step_name,
        profile=profile,
        state=state,
        skill_names=skill_names,
        skill_loader=skill_loader,
        handler=handler,
        approval_callback=approval_callback,
        goal=goal,
        adversarial_reviewer=adversarial_reviewer,
        telemetry_callback=telemetry_callback,
        roadblock_callback=roadblock_callback,
        ratchet_record=ratchet_record,
        gates_catalog_path=gates_catalog_path,
        failures_catalog_path=failures_catalog_path,
        resilience_catalog_path=resilience_catalog_path,
        input_formats_catalog_path=input_formats_catalog_path,
        models_catalog_path=models_catalog_path,
        routers_catalog_path=routers_catalog_path,
        resilience_policy_id=resilience_policy_id,
        input_format_id=input_format_id,
        router_id=router_id,
        shadow_router_id=shadow_router_id,
        usage_snapshot=usage_snapshot,
        allow_planned_models=allow_planned_models,
        require_model_slot=require_model_slot,
        sleep_fn=sleep_fn,
        pacing_mode=pacing_mode,
        usage_update_mode=usage_update_mode,
        usage_snapshot_callback=usage_snapshot_callback,
        base_dir=base_dir,
        episode_id=episode_id,
        step_index=step_index,
        input_formats=loaded["input_formats"],
        active_input_format=loaded["active_input_format"],
        active_loop_topology=active_topology,
        roadblock_policy=rb_policy,
        resolved_roadblock_log_path=_resolve_companion_log_path(
            target_path, rb_policy, roadblock_log_path
        ),
        telemetry_redact_pii=bool(loaded.get("telemetry_redact_pii", True)),
        working_usage_snapshot=_clone_initial_usage_snapshot(usage_snapshot),
        active_pacing_mode=str(loaded["active_pacing_mode"]),
        active_usage_update_policy=dict(loaded["active_usage_update_policy"]),
        approval_decision=evaluate_approval_policy(profile, goal),
    )
    stage_error = _execute_stage_sequence(ctx, sequence, loaded["resilience_policies"])
    if stage_error is not None:
        return _build_blocked_step_response(ctx, stage_error)
    return _build_success_step_response(ctx)


def _evaluate_loop_outcome(
    step_result: Mapping[str, Any],
    stop_conditions: Sequence[str],
    repeated_phase_count: int,
    loop_threshold: int,
) -> tuple[str, str] | None:
    """Evaluate profile halt conditions after a completed microstep."""
    status = str(step_result.get("status", ""))
    reason = str(step_result.get("reason", ""))
    state = step_result.get("state")
    phase = state.get("phase") if isinstance(state, Mapping) else None

    outcome: tuple[str, str] | None = None
    if status == "blocked":
        if step_result.get("circuit_breaker_tripped") is True:
            outcome = ("blocked", "circuit_breaker_tripped")
        elif reason.startswith("human_approval_required") and (
            "human_approval_required" in stop_conditions
        ):
            outcome = ("blocked", "human_approval_required")
        elif "deterministic_gate_blocked" in stop_conditions:
            outcome = ("blocked", "deterministic_gate_blocked")
        else:
            outcome = ("blocked", "step_blocked")
    elif status == "reviewed" and "review_checks_complete" in stop_conditions:
        outcome = ("completed", "review_checks_complete")
    elif phase == "COMPLETE" and "ledger_phase_complete" in stop_conditions:
        outcome = ("completed", "ledger_phase_complete")
    elif repeated_phase_count >= loop_threshold:
        outcome = ("halted", "loop_detected")

    return outcome


def _resolve_next_step(current_step: str, step_result: Mapping[str, Any]) -> str:
    """Follow validated ``delta['next_step']`` transitions when present."""
    if step_result.get("status") not in {"committed", "reviewed"}:
        return current_step
    delta = step_result.get("delta")
    if isinstance(delta, Mapping):
        next_step = delta.get("next_step")
        if isinstance(next_step, str) and next_step.strip():
            return next_step.strip()
    return current_step


def _build_loop_response(  # noqa: PLR0913
    *,
    status: str,
    stop_reason: str,
    harness_id: str,
    iterations: int,
    sequence: Sequence[str],
    last_result: Mapping[str, Any],
    trajectory: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """Assemble a uniform bounded-loop response including RL-ready trajectory metadata."""
    response: dict[str, Any] = {
        "status": status,
        "stop_reason": stop_reason,
        "harness_id": harness_id,
        "iterations": iterations,
        "execution_sequence": list(sequence),
        "last_result": dict(last_result),
        "state": last_result.get("state"),
        "trajectory": list(trajectory),
    }
    if isinstance(last_result.get("updated_usage_snapshot"), Mapping):
        response["updated_usage_snapshot"] = dict(last_result["updated_usage_snapshot"])
    if isinstance(last_result.get("loop_topology_id"), str):
        response["loop_topology_id"] = last_result["loop_topology_id"]
    return response


def run_loop(  # noqa: PLR0913
    step_name: str = "init",
    ledger_path: Path | None = None,
    skill_names: Sequence[str] | None = None,
    skill_loader: SkillLoader | None = None,
    handler: StepHandler | None = None,
    harness_id: str | None = None,
    harnesses_catalog_path: Path = HARNESSES_CATALOG_PATH,
    approval_callback: ApprovalCallback | None = None,
    goal: Mapping[str, Any] | None = None,
    adversarial_reviewer: AdversarialCallback | None = None,
    telemetry_callback: TelemetryCallback | None = None,
    ratchet_record: Mapping[str, Any] | None = None,
    gates_catalog_path: Path = GATES_CATALOG_PATH,
    failures_catalog_path: Path = FAILURES_CATALOG_PATH,
    resilience_catalog_path: Path = RESILIENCE_CATALOG_PATH,
    resilience_policy_id: str | None = None,
    roadblock_callback: RoadblockCallback | None = None,
    base_dir: Path = Path("."),
    input_formats_catalog_path: Path = INPUT_FORMATS_CATALOG_PATH,
    input_format_id: str | None = None,
    models_catalog_path: Path = MODELS_CATALOG_PATH,
    routers_catalog_path: Path = ROUTERS_CATALOG_PATH,
    router_id: str | None = None,
    shadow_router_id: str | None = None,
    usage_snapshot: Mapping[str, Any] | None = None,
    roadblock_persistence_mode: str | None = None,
    roadblock_log_path: Path | None = None,
    allow_planned_models: bool = False,
    require_model_slot: bool = False,
    sleep_fn: SleepFn | None = None,
    pacing_mode: str | None = None,
    usage_update_mode: str | None = None,
    usage_snapshot_callback: UsageSnapshotCallback | None = None,
    loop_topologies_catalog_path: Path = LOOP_TOPOLOGIES_CATALOG_PATH,
    loop_topology_id: str | None = None,
) -> dict[str, Any]:
    """Execute a bounded, goal-adaptive microstep loop governed by JSON catalogs."""
    profile, profile_error = resolve_harness_profile(
        harness_id,
        catalog_path=harnesses_catalog_path,
    )
    if profile_error is not None or profile is None:
        return {
            "status": "blocked",
            "stop_reason": "invalid_harness_catalog",
            "reason": f"harness profile failed: {profile_error}",
            "iterations": 0,
            "trajectory": [],
        }

    _active_topology, sequence, seq_error = _resolve_step_topology_and_sequence(
        profile,
        goal=goal,
        loop_topologies_catalog_path=loop_topologies_catalog_path,
        loop_topology_id=loop_topology_id,
    )
    if seq_error is not None:
        return {
            "status": "blocked",
            "stop_reason": "invalid_execution_sequence",
            "reason": seq_error,
            "harness_id": profile["harness_id"],
            "iterations": 0,
            "trajectory": [],
        }

    max_iterations = resolve_effective_max_iterations(profile, goal=goal)
    loop_threshold = int(profile["loop_detection_threshold"])
    max_wall_clock = int(profile["max_wall_clock_seconds"])
    stop_conditions = tuple(profile["stop_conditions"])
    started = time.monotonic()
    episode_id = f"ep-{profile['harness_id']}-{int(started * 1000)}"

    last_result: dict[str, Any] = {}
    trajectory: list[dict[str, Any]] = []
    last_phase: str | None = None
    repeated_phase_count = 0
    iterations = 0
    current_step = step_name
    current_usage_snapshot: Mapping[str, Any] | None = usage_snapshot

    for _ in range(max_iterations):
        if time.monotonic() - started >= max_wall_clock:
            return _build_loop_response(
                status="halted",
                stop_reason="max_wall_clock_exceeded",
                harness_id=profile["harness_id"],
                iterations=iterations,
                sequence=sequence,
                last_result=last_result,
                trajectory=trajectory,
            )

        iterations += 1
        executed_step = current_step
        last_result = run_step(
            step_name=executed_step,
            ledger_path=ledger_path,
            skill_names=skill_names,
            skill_loader=skill_loader,
            handler=handler,
            harness_id=profile["harness_id"],
            harnesses_catalog_path=harnesses_catalog_path,
            approval_callback=approval_callback,
            goal=goal,
            adversarial_reviewer=adversarial_reviewer,
            telemetry_callback=telemetry_callback,
            ratchet_record=ratchet_record,
            gates_catalog_path=gates_catalog_path,
            failures_catalog_path=failures_catalog_path,
            resilience_catalog_path=resilience_catalog_path,
            resilience_policy_id=resilience_policy_id,
            roadblock_callback=roadblock_callback,
            base_dir=base_dir,
            episode_id=episode_id,
            step_index=iterations,
            input_formats_catalog_path=input_formats_catalog_path,
            input_format_id=input_format_id,
            models_catalog_path=models_catalog_path,
            routers_catalog_path=routers_catalog_path,
            router_id=router_id,
            shadow_router_id=shadow_router_id,
            usage_snapshot=current_usage_snapshot,
            roadblock_persistence_mode=roadblock_persistence_mode,
            roadblock_log_path=roadblock_log_path,
            allow_planned_models=allow_planned_models,
            require_model_slot=require_model_slot,
            sleep_fn=sleep_fn,
            pacing_mode=pacing_mode,
            usage_update_mode=usage_update_mode,
            usage_snapshot_callback=usage_snapshot_callback,
            loop_topologies_catalog_path=loop_topologies_catalog_path,
            loop_topology_id=loop_topology_id,
        )
        if isinstance(last_result.get("updated_usage_snapshot"), Mapping):
            current_usage_snapshot = last_result["updated_usage_snapshot"]
        state = last_result.get("state")
        current_phase = (
            str(state["phase"]) if isinstance(state, Mapping) and "phase" in state else None
        )
        trajectory.append(
            {
                "iteration": iterations,
                "step_name": executed_step,
                "phase_after": current_phase,
                "status": last_result.get("status"),
                "stages_executed": list(last_result.get("stages_executed", [])),
                "reward_signal": last_result.get("reward_signal", 0.0),
            }
        )
        current_step = _resolve_next_step(executed_step, last_result)
        if current_phase is not None and current_phase == last_phase:
            repeated_phase_count += 1
        else:
            last_phase = current_phase
            repeated_phase_count = 1 if current_phase is not None else 0

        outcome = _evaluate_loop_outcome(
            last_result,
            stop_conditions,
            repeated_phase_count,
            loop_threshold,
        )
        if outcome is not None:
            loop_status, stop_reason = outcome
            return _build_loop_response(
                status=loop_status,
                stop_reason=stop_reason,
                harness_id=profile["harness_id"],
                iterations=iterations,
                sequence=sequence,
                last_result=last_result,
                trajectory=trajectory,
            )

    return _build_loop_response(
        status="halted",
        stop_reason="max_iterations_reached",
        harness_id=profile["harness_id"],
        iterations=iterations,
        sequence=sequence,
        last_result=last_result,
        trajectory=trajectory,
    )
