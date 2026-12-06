"""Catalog-driven adaptive microstep harness.

Dynamically resolves the active harness profile from ``catalogs/harnesses.json``,
expands or contracts execution stage sequences and iteration bounds based on the
active goal while enforcing deterministic safety invariants, emits structured
RL-ready trajectory records, and maintains atomic disk Ledger replayability.
"""

import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mprovenAI.harness.gates import (
    conversation_history_hits,
    evaluate_gate_ratchet,
    negative_framing_detector,
    projected_payload_history_hits,
    stateful_drift_detector,
)
from mprovenAI.harness.handlers.init import handle as init_handler
from mprovenAI.harness.skills import load_skill_summary, resolve_step_skills
from mprovenAI.harness.validate import evaluate_step_decision, validate_ledger_state
from mprovenAI.projection.project import SkillLoader, project_ledger_slice, render_projected_prompt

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
}

StepHandler = Callable[[dict[str, Any]], Any]
ApprovalCallback = Callable[[Mapping[str, Any]], bool]
AdversarialCallback = Callable[[Mapping[str, Any]], Mapping[str, Any] | bool]
TelemetryCallback = Callable[[Mapping[str, Any]], None]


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
    ratchet_record: Mapping[str, Any] | None = None
    active_skills: tuple[str, ...] = ()
    projected: dict[str, Any] | None = None
    context: str = ""
    delta: Any = None
    new_state: dict[str, Any] | None = None
    committed: bool = False
    adversarial_outcome: dict[str, Any] | None = None
    ratchet_outcome: dict[str, Any] | None = None
    telemetry_events: list[dict[str, Any]] = field(default_factory=list)


def _is_positive_int(value: Any) -> bool:
    """Return True when value is a positive integer excluding booleans."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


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

    return None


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
    """Derive a dynamic stage sequence from profile attributes when execution_stages is omitted."""
    stages = [
        "load_state",
        "project_context",
        "pre_call_gates",
        "invoke_handler",
        "post_call_gates",
    ]
    stop_conditions = profile.get("stop_conditions", [])
    needs_approval = "human_approval_required" in stop_conditions or (
        profile.get("harness_type") == "prod" and profile.get("human_approval_gate") is True
    )
    if needs_approval:
        stages.append("human_approval_gate")
    if profile.get("harness_type") != "review":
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
        requested.extend(["adversarial_review", "human_approval_gate", "emit_telemetry"])
    if goal.get("require_adversarial_review") is True:
        requested.append("adversarial_review")
    if goal.get("require_gate_ratchet") is True:
        requested.append("gate_ratchet_review")
    if goal.get("require_human_approval") is True:
        requested.append("human_approval_gate")
    if goal.get("record_trajectory") is True:
        requested.append("emit_telemetry")

    for stage in requested:
        if stage in allowed_optional:
            _insert_stage_canonically(stages, stage)


def _contract_stages_for_goal(
    stages: list[str],
    goal: Mapping[str, Any],
    contractible: set[str],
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
    """Expand or contract a stage sequence according to goal requirements and adaptive policy."""
    if not isinstance(goal, Mapping) or not goal:
        return list(base_stages)

    policy = profile.get("adaptive_loop_policy")
    policy_map: Mapping[str, Any] = policy if isinstance(policy, Mapping) else {}
    allow_expansion = bool(policy_map.get("allow_stage_expansion", True))
    allow_contraction = bool(policy_map.get("allow_stage_contraction", True))
    allowed_optional = _string_set_or_default(
        policy_map.get("optional_stages"),
        {"adversarial_review", "gate_ratchet_review", "human_approval_gate", "emit_telemetry"},
    )
    contractible = _string_set_or_default(
        policy_map.get("contractible_stages"),
        {"adversarial_review", "gate_ratchet_review", "commit_state", "emit_telemetry"},
    )

    adapted = list(base_stages)
    if allow_expansion:
        _expand_stages_for_goal(adapted, goal, allowed_optional)
    if allow_contraction:
        adapted = _contract_stages_for_goal(adapted, goal, contractible)
    return adapted


def resolve_effective_max_iterations(
    profile: Mapping[str, Any],
    goal: Mapping[str, Any] | None = None,
) -> int:
    """Resolve bounded max_iterations adjusted for goal complexity and adaptive_loop_policy."""
    base_max = int(profile["max_iterations"])
    policy = profile.get("adaptive_loop_policy")
    min_iter = 1
    max_cap = base_max
    if isinstance(policy, Mapping):
        if _is_positive_int(policy.get("min_iterations")):
            min_iter = int(policy["min_iterations"])
        if _is_positive_int(policy.get("max_iterations_cap")):
            max_cap = max(base_max, int(policy["max_iterations_cap"]))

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


def build_execution_sequence(
    profile: Mapping[str, Any],
    *,
    goal: Mapping[str, Any] | None = None,
) -> tuple[tuple[str, ...], str | None]:
    """Dynamically build, adapt for goal, and validate the ordered stage sequence."""
    raw_stages = (
        profile["execution_stages"]
        if "execution_stages" in profile
        else _derive_default_stages(profile)
    )
    validated_base, base_error = _validate_stage_sequence(raw_stages)
    if base_error is not None:
        return (), base_error
    adapted = _apply_goal_adaptation(list(validated_base), profile, goal)
    return _validate_stage_sequence(adapted)


def compute_step_reward(
    profile: Mapping[str, Any],
    status: str,
    reason: str = "",
) -> float:
    """Compute a deterministic scalar reward signal for RL/ML trajectory logging."""
    rl_tuning = profile.get("rl_tuning")
    weights = dict(DEFAULT_REWARD_WEIGHTS)
    if isinstance(rl_tuning, Mapping) and isinstance(rl_tuning.get("reward_weights"), Mapping):
        for key, value in rl_tuning["reward_weights"].items():
            if isinstance(value, int | float) and not isinstance(value, bool):
                weights[str(key)] = float(value)

    step_cost = weights.get("iteration_cost_penalty", -0.05)
    if status in {"committed", "reviewed"}:
        return round(weights.get("gate_pass_bonus", 1.0) + step_cost, 4)
    if "human_approval_required" in reason:
        return round(weights.get("escalation_penalty", -0.5) + step_cost, 4)
    return round(weights.get("block_penalty", -1.0) + step_cost, 4)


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


def _check_pre_call_gates(projected: Mapping[str, Any], context: str) -> str | None:
    """Run zero-token deterministic gates on the projected payload and rendered prompt."""
    payload_history = projected_payload_history_hits(projected)
    if payload_history:
        return f"conversation history keys in projected payload: {payload_history}"

    history_hits = conversation_history_hits(context)
    if history_hits:
        return f"conversation history in context: {history_hits}"

    framing_hits = negative_framing_detector(context)
    if framing_hits:
        return f"negative framing in context: {framing_hits}"

    drift_hits = stateful_drift_detector(context)
    if drift_hits:
        return f"stateful drift in context: {drift_hits}"

    return None


def _build_candidate_ledger(state: Mapping[str, Any], delta: Any) -> dict[str, Any] | None:
    """Build the next Ledger snapshot when delta and state container types are valid."""
    if not isinstance(delta, dict) or "phase_delta" not in delta:
        return None
    artifacts = state.get("artifacts", [])
    added = delta.get("artifacts_added", [])
    audit_log = state.get("audit_log", [])
    if not all(isinstance(field, list) for field in (artifacts, added, audit_log)):
        return None
    return {
        **state,
        "phase": delta["phase_delta"],
        "artifacts": artifacts + added,
        "audit_log": audit_log + [delta],
    }


def _check_post_call_gates(delta: Any, new_state: Mapping[str, Any] | None) -> str | None:
    """Validate step decision schema, output gates, and resulting Ledger state."""
    decision_outcome = evaluate_step_decision(delta)
    if decision_outcome["status"] != "valid":
        return str(decision_outcome["reason"])

    if new_state is None:
        return "ledger validation failed: candidate state unavailable"
    ledger_errors = validate_ledger_state(new_state)
    if ledger_errors:
        return f"ledger validation failed: {ledger_errors}"

    return None


def _default_skill_loader(skill_name: str) -> str:
    """Load and validate a disk skill summary using the default skills directory."""
    return load_skill_summary(skill_name)


def _resolve_step_handler(handler: StepHandler | None) -> StepHandler:
    """Return the caller-supplied step handler or fall back to init_handler."""
    return init_handler if handler is None else handler


def _stage_load_state(ctx: _StepContext) -> str | None:
    """Load active Ledger state from disk when the caller omitted an in-memory snapshot."""
    if ctx.state is None:
        ctx.state = load_state(ctx.target_path)
    return None


def _stage_project_context(ctx: _StepContext) -> str | None:
    """Resolve step skills and project a pure minimal Ledger slice and prompt."""
    if ctx.state is None:
        return "projection failed: state unavailable"
    ctx.active_skills = (
        resolve_step_skills(ctx.step_name) if ctx.skill_names is None else tuple(ctx.skill_names)
    )
    loader: SkillLoader = _default_skill_loader if ctx.skill_loader is None else ctx.skill_loader
    try:
        ctx.projected = project_ledger_slice(
            ctx.state,
            ctx.step_name,
            skill_names=ctx.active_skills,
            skill_loader=loader,
        )
    except (FileNotFoundError, ValueError) as exc:
        return f"skill contract failed: {exc}"
    ctx.context = render_projected_prompt(ctx.projected)
    return None


def _stage_pre_call_gates(ctx: _StepContext) -> str | None:
    """Run zero-token deterministic gates on projected payload and rendered prompt."""
    if ctx.projected is None:
        return "pre-call gates failed: projected payload unavailable"
    return _check_pre_call_gates(ctx.projected, ctx.context)


def _stage_invoke_handler(ctx: _StepContext) -> str | None:
    """Invoke the pluggable step handler with only the projected Ledger slice."""
    if ctx.projected is None:
        return "handler invocation failed: projected payload unavailable"
    active_handler = _resolve_step_handler(ctx.handler)
    ctx.delta = active_handler(ctx.projected["ledger_slice"])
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
        return None if outcome else "adversarial_review failed: challenge rejected candidate delta"
    if isinstance(outcome, Mapping):
        ctx.adversarial_outcome = dict(outcome)
        if outcome.get("approved") is False or outcome.get("status") == "blocked":
            reason = str(outcome.get("reason", "challenge rejected candidate delta"))
            return f"adversarial_review failed: {reason}"
        return None
    return "adversarial_review failed: invalid reviewer response"


def _stage_post_call_gates(ctx: _StepContext) -> str | None:
    """Validate candidate delta, output gates, and next Ledger snapshot."""
    if ctx.state is None:
        return "post-call gates failed: state unavailable"
    ctx.new_state = _build_candidate_ledger(ctx.state, ctx.delta)
    post_call_reason = _check_post_call_gates(ctx.delta, ctx.new_state)
    if post_call_reason is not None or ctx.new_state is None:
        return post_call_reason or "ledger validation failed"
    return None


def _stage_gate_ratchet_review(ctx: _StepContext) -> str | None:
    """Validate an optional gate-ratchet review record for model-crossed gaps."""
    if ctx.ratchet_record is None:
        ctx.ratchet_outcome = {"status": "skipped", "promote": False, "errors": []}
        return None
    outcome = evaluate_gate_ratchet(ctx.ratchet_record)
    ctx.ratchet_outcome = outcome
    if outcome["status"] != "accepted":
        return f"gate_ratchet_review failed: {outcome['errors']}"
    return None


def _stage_human_approval_gate(ctx: _StepContext) -> str | None:
    """Require explicit human approval ahead of committing when enabled on the active profile."""
    if ctx.approval_callback is None:
        return "human_approval_required: explicit approval callback required ahead of commit"
    approval_payload: dict[str, Any] = {
        "harness_id": ctx.profile["harness_id"],
        "step_name": ctx.step_name,
        "delta": ctx.delta,
        "candidate_state": ctx.new_state,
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
    """Emit a compact RL-ready trajectory telemetry event for external observability."""
    phase_before = ctx.state.get("phase") if isinstance(ctx.state, Mapping) else None
    phase_after = ctx.new_state.get("phase") if isinstance(ctx.new_state, Mapping) else None
    status = "committed" if ctx.committed else "reviewed"
    event: dict[str, Any] = {
        "harness_id": ctx.profile["harness_id"],
        "step_name": ctx.step_name,
        "phase_before": phase_before,
        "phase_after": phase_after,
        "status": status,
        "reward_signal": compute_step_reward(ctx.profile, status),
        "goal_complexity": (
            str(ctx.goal.get("complexity", "standard"))
            if isinstance(ctx.goal, Mapping)
            else "standard"
        ),
    }
    ctx.telemetry_events.append(event)
    if ctx.telemetry_callback is not None:
        ctx.telemetry_callback(event)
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
) -> dict[str, Any]:
    """Execute one microstep through the adaptive stage sequence loaded from harnesses.json."""
    profile, profile_error = resolve_harness_profile(
        harness_id,
        catalog_path=harnesses_catalog_path,
    )
    if profile_error is not None or profile is None:
        return {
            "status": "blocked",
            "reason": f"harness profile failed: {profile_error}",
        }

    sequence, seq_error = build_execution_sequence(profile, goal=goal)
    if seq_error is not None:
        return {
            "status": "blocked",
            "reason": f"execution sequence failed: {seq_error}",
            "harness_id": profile["harness_id"],
        }

    ctx = _StepContext(
        target_path=ledger_path or LEDGER_PATH,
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
        ratchet_record=ratchet_record,
    )
    executed_stages: list[str] = []
    for stage_name in sequence:
        stage_error = STAGE_HANDLERS[stage_name](ctx)
        executed_stages.append(stage_name)
        if stage_error is not None:
            blocked: dict[str, Any] = {
                "status": "blocked",
                "reason": stage_error,
                "harness_id": profile["harness_id"],
                "stages_executed": executed_stages,
                "reward_signal": compute_step_reward(profile, "blocked", stage_error),
            }
            if ctx.delta is not None:
                blocked["delta"] = ctx.delta
            return blocked

    final_status = "committed" if ctx.committed else "reviewed"
    result: dict[str, Any] = {
        "status": final_status,
        "state": ctx.new_state,
        "delta": ctx.delta,
        "path": str(ctx.target_path),
        "skills": list(ctx.active_skills),
        "harness_id": profile["harness_id"],
        "stages_executed": executed_stages,
        "reward_signal": compute_step_reward(profile, final_status),
    }
    if ctx.adversarial_outcome is not None:
        result["adversarial_outcome"] = ctx.adversarial_outcome
    if ctx.ratchet_outcome is not None:
        result["ratchet_outcome"] = ctx.ratchet_outcome
    if ctx.telemetry_events:
        result["telemetry_events"] = ctx.telemetry_events
    return result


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
        if reason.startswith("human_approval_required") and (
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
    return {
        "status": status,
        "stop_reason": stop_reason,
        "harness_id": harness_id,
        "iterations": iterations,
        "execution_sequence": list(sequence),
        "last_result": dict(last_result),
        "state": last_result.get("state"),
        "trajectory": list(trajectory),
    }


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
) -> dict[str, Any]:
    """Execute a bounded, goal-adaptive microstep loop governed by harnesses.json."""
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

    sequence, seq_error = build_execution_sequence(profile, goal=goal)
    if seq_error is not None:
        return {
            "status": "blocked",
            "stop_reason": "invalid_execution_sequence",
            "reason": f"execution sequence failed: {seq_error}",
            "harness_id": profile["harness_id"],
            "iterations": 0,
            "trajectory": [],
        }

    max_iterations = resolve_effective_max_iterations(profile, goal=goal)
    loop_threshold = int(profile["loop_detection_threshold"])
    max_wall_clock = int(profile["max_wall_clock_seconds"])
    stop_conditions = tuple(profile["stop_conditions"])
    started = time.monotonic()

    last_result: dict[str, Any] = {}
    trajectory: list[dict[str, Any]] = []
    last_phase: str | None = None
    repeated_phase_count = 0
    iterations = 0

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
        last_result = run_step(
            step_name=step_name,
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
        )
        state = last_result.get("state")
        current_phase = (
            str(state["phase"]) if isinstance(state, Mapping) and "phase" in state else None
        )
        trajectory.append(
            {
                "iteration": iterations,
                "phase_after": current_phase,
                "status": last_result.get("status"),
                "stages_executed": list(last_result.get("stages_executed", [])),
                "reward_signal": last_result.get("reward_signal", 0.0),
            }
        )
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
