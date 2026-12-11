"""Loop topology parity checks for harnesses and candidate catalog entries."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks import (
    CORE_LOOP_STAGES,
    HARNESSES_CATALOG_PATH,
    LOOP_TOPOLOGIES_CATALOG_PATH,
    STAGE_ORDER_PAIRS,
    STAGE_PREREQUISITES,
    VALID_LOOP_STAGES,
)
from mprovenAI.harness.catalog_hygiene_checks.loaders import _read_json_dict


def _check_stage_positions(label: str, positions: Mapping[str, int]) -> list[str]:
    """Verify prerequisite and canonical ordering invariants across stage positions."""
    errors: list[str] = []
    for stage, required_before in STAGE_PREREQUISITES:
        if stage not in positions:
            continue
        for dep in required_before:
            if dep not in positions or positions[dep] > positions[stage]:
                errors.append(f"{label}: {dep} must precede {stage}")
    for earlier, later in STAGE_ORDER_PAIRS:
        if earlier in positions and later in positions and positions[earlier] > positions[later]:
            errors.append(f"{label}: {earlier} must precede {later}")
    return errors


def _validate_stage_list(label: str, raw_stages: Any) -> list[str]:
    """Validate stage names, uniqueness, core presence, and ordering invariants."""
    if not isinstance(raw_stages, list) or not raw_stages:
        return [f"{label}: execution_stages must be a non-empty list"]
    positions: dict[str, int] = {}
    errors: list[str] = []
    for index, stage in enumerate(raw_stages):
        if not isinstance(stage, str) or stage not in VALID_LOOP_STAGES:
            errors.append(f"{label}: unknown execution stage {stage!r}")
        elif stage in positions:
            errors.append(f"{label}: duplicate execution stage {stage!r}")
        else:
            positions[stage] = index
    for core_stage in sorted(CORE_LOOP_STAGES):
        if core_stage not in positions:
            errors.append(f"{label}: missing core invariant stage {core_stage!r}")
    errors.extend(_check_stage_positions(label, positions))
    return errors


def _validate_contractible_stages(label: str, policy: Any) -> list[str]:
    """Confirm contractible_stages keeps core invariant stages locked."""
    if not isinstance(policy, Mapping):
        return []
    raw_contractible = policy.get("contractible_stages", [])
    if not isinstance(raw_contractible, list):
        return [f"{label}: contractible_stages must be an array"]
    errors: list[str] = []
    for stage in raw_contractible:
        if not isinstance(stage, str) or stage not in VALID_LOOP_STAGES:
            errors.append(f"{label}: unknown contractible stage {stage!r}")
        elif stage in CORE_LOOP_STAGES:
            errors.append(f"{label}: core stage {stage!r} cannot appear in contractible_stages")
    return errors


def _validate_single_topology_entry(entry: Mapping[str, Any]) -> list[str]:
    """Validate one loop topology entry for stage ordering, commit parity, and safety."""
    topo_id = str(entry.get("topology_id", "")).strip() or "<missing_topology_id>"
    label = f"loop_topology {topo_id!r}"
    stages = entry.get("execution_stages")
    errors = _validate_stage_list(label, stages)
    if isinstance(stages, list):
        commits_flag = entry.get("commits_state")
        has_commit = "commit_state" in stages
        if isinstance(commits_flag, bool) and commits_flag != has_commit:
            errors.append(
                f"{label}: commits_state={commits_flag} disagrees with commit_state in stages"
            )
    errors.extend(_validate_contractible_stages(label, entry.get("adaptive_defaults")))
    return errors


def _validate_single_harness_parity(
    harness: Mapping[str, Any],
    topologies_by_id: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Verify one harness profile references a valid loop topology without inline duplication."""
    harness_id = str(harness.get("harness_id", "")).strip() or "<missing_harness_id>"
    label = f"harness {harness_id!r}"
    errors: list[str] = []

    if "execution_stages" in harness:
        errors.append(
            f"{label}: retired inline execution_stages present; "
            "use default_loop_topology_id referencing catalogs/loop_topologies.json"
        )

    topo_id = str(harness.get("default_loop_topology_id", "")).strip()
    if not topo_id:
        return [*errors, f"{label}: missing default_loop_topology_id"]

    topology = topologies_by_id.get(topo_id)
    if topology is None:
        return [*errors, f"{label}: default_loop_topology_id {topo_id!r} absent from catalog"]

    if harness.get("status") == "active" and topology.get("status") != "active":
        errors.append(f"{label}: active harness references non-active topology {topo_id!r}")

    approval = harness.get("approval_policy")
    stages = topology.get("execution_stages", [])
    if (
        isinstance(approval, Mapping)
        and approval.get("mode") == "always"
        and isinstance(stages, list)
        and "human_approval_gate" not in stages
    ):
        errors.append(
            f"{label}: approval_policy mode 'always' requires human_approval_gate in {topo_id!r}"
        )

    errors.extend(_validate_contractible_stages(label, harness.get("adaptive_loop_policy")))
    return errors


def _index_topologies(raw_topologies: Sequence[Any]) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Index loop topologies by unique topology_id and validate each topology entry."""
    by_id: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for index, entry in enumerate(raw_topologies):
        if not isinstance(entry, dict):
            errors.append(f"loop_topologies[{index}]: expected JSON object")
            continue
        topo_id = str(entry.get("topology_id", "")).strip()
        if not topo_id:
            errors.append(f"loop_topologies[{index}]: missing topology_id")
            continue
        if topo_id in by_id:
            errors.append(f"loop_topologies: duplicate topology_id {topo_id!r}")
            continue
        by_id[topo_id] = entry
        errors.extend(_validate_single_topology_entry(entry))
    return by_id, errors


def validate_harness_topology_parity(
    base_dir: Path = Path("."),
    *,
    harnesses_path: Path | None = None,
    loop_topologies_path: Path | None = None,
) -> list[str]:
    """Enforce single-source-of-truth loop topology parity across harnesses and topologies."""
    h_path = harnesses_path or (base_dir / HARNESSES_CATALOG_PATH)
    t_path = loop_topologies_path or (base_dir / LOOP_TOPOLOGIES_CATALOG_PATH)
    h_data, h_err = _read_json_dict(h_path)
    t_data, t_err = _read_json_dict(t_path)
    load_errors = [err for err in (h_err, t_err) if err is not None]
    if load_errors or h_data is None or t_data is None:
        return load_errors

    raw_topologies = t_data.get("loop_topologies")
    raw_harnesses = h_data.get("harnesses")
    if not isinstance(raw_topologies, list):
        return [f"{t_path}: missing or invalid 'loop_topologies' array"]
    if not isinstance(raw_harnesses, list):
        return [f"{h_path}: missing or invalid 'harnesses' array"]

    topologies_by_id, errors = _index_topologies(raw_topologies)
    for index, harness in enumerate(raw_harnesses):
        if not isinstance(harness, Mapping):
            errors.append(f"harnesses[{index}]: expected JSON object")
            continue
        errors.extend(_validate_single_harness_parity(harness, topologies_by_id))
    return errors


def _check_candidate_topology_parity(
    target_catalog: str,
    entry_payload: Mapping[str, Any],
    *,
    base_dir: Path,
) -> list[str]:
    """Run topology parity checks for candidate harness or loop_topology entries."""
    if target_catalog == "loop_topologies.json":
        return _validate_single_topology_entry(entry_payload)
    if target_catalog != "harnesses.json":
        return []
    topo_data, topo_err = _read_json_dict(base_dir / LOOP_TOPOLOGIES_CATALOG_PATH)
    if topo_err is not None or topo_data is None:
        return [topo_err or "loop_topologies catalog unavailable"]
    topologies_by_id, idx_errs = _index_topologies(topo_data.get("loop_topologies", []))
    return idx_errs + _validate_single_harness_parity(entry_payload, topologies_by_id)
