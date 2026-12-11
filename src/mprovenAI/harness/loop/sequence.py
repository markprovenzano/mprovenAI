"""Goal-adaptive execution sequences, topology selection, and step rewards."""

from collections.abc import (
    Mapping,
    Sequence,
)
from pathlib import Path
from typing import Any

from mprovenAI.harness.loop.context import (
    CORE_INVARIANT_STAGES,
    DEFAULT_REWARD_WEIGHTS,
    STAGE_CANONICAL_RANK,
    VALID_EXECUTION_STAGES,
)
from mprovenAI.harness.loop.profiles import (
    _derive_default_stages,
    _is_positive_int,
)
from mprovenAI.harness.runtime_policy import (
    LOOP_TOPOLOGIES_CATALOG_PATH,
    evaluate_approval_policy,
    load_loop_topologies_catalog,
    resolve_loop_topology,
)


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
