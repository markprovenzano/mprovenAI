"""Deterministic catalog hygiene, topology parity, onboarding, and retention checks.

Enforces single-source-of-truth loop topology parity between ``catalogs/harnesses.json``
and ``catalogs/loop_topologies.json``, validates new catalogs and individual catalog
entries ahead of activation, protects long-term foundational catalogs against automated
retirement, and audits oversized or overlapping catalogs against declared curation bounds.
"""

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.code_checks import (
    check_model_slot_readiness,
    find_fallback_chain_issues,
    scan_text_for_secrets,
)
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.skills import validate_inline_skill_entry
from mprovenAI.harness.validate import load_schema, validate_payload

META_CATALOG_PATH = Path("catalogs/meta.json")
GATES_CATALOG_PATH = Path("catalogs/gates.json")
HARNESSES_CATALOG_PATH = Path("catalogs/harnesses.json")
LOOP_TOPOLOGIES_CATALOG_PATH = Path("catalogs/loop_topologies.json")
CATALOG_ONBOARDING_SCHEMA_PATH = Path("catalogs/schemas/catalog_onboarding.json")
CATALOG_ENTRY_ONBOARDING_SCHEMA_PATH = Path("catalogs/schemas/catalog_entry_onboarding.json")

DEFAULT_PROTECTED_RETENTION_CLASSES: frozenset[str] = frozenset(
    {"protected_core", "long_term_foundation"}
)

VALID_LOOP_STAGES: frozenset[str] = frozenset(
    {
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
    }
)

CORE_LOOP_STAGES: frozenset[str] = frozenset(
    {
        "load_state",
        "project_context",
        "pre_call_gates",
        "invoke_handler",
        "post_call_gates",
    }
)

STAGE_PREREQUISITES: tuple[tuple[str, tuple[str, ...]], ...] = (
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

STAGE_ORDER_PAIRS: tuple[tuple[str, str], ...] = (
    ("adversarial_review", "post_call_gates"),
    ("gate_ratchet_review", "commit_state"),
    ("human_approval_gate", "commit_state"),
    ("commit_state", "emit_telemetry"),
)


def _read_json_dict(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Defensively load a UTF-8 JSON object from disk."""
    if not path.is_file():
        return None, f"catalog file missing: {path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"malformed JSON ({path}): {exc}"
    if not isinstance(data, dict):
        return None, f"expected JSON object at root ({path})"
    return data, None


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


def load_catalog_registry(
    meta_path: Path = META_CATALOG_PATH,
) -> tuple[dict[str, dict[str, Any]], set[str], list[str]]:
    """Load the authoritative catalog registry and protected retention classes from meta.json."""
    data, err = _read_json_dict(meta_path)
    if err is not None or data is None:
        return {}, set(DEFAULT_PROTECTED_RETENTION_CLASSES), [err or f"unable to read {meta_path}"]

    raw_protected = data.get("protected_retention_classes")
    protected = (
        {str(item).strip() for item in raw_protected if isinstance(item, str) and item.strip()}
        if isinstance(raw_protected, list) and raw_protected
        else set(DEFAULT_PROTECTED_RETENTION_CLASSES)
    )

    raw_registry = data.get("catalog_registry")
    if not isinstance(raw_registry, list):
        return {}, protected, [f"{meta_path}: missing or invalid 'catalog_registry' array"]

    registry: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for index, entry in enumerate(raw_registry):
        if not isinstance(entry, dict):
            errors.append(f"{meta_path}: catalog_registry[{index}] expected JSON object")
            continue
        catalog_file = str(entry.get("catalog_file", "")).strip()
        if not catalog_file:
            errors.append(f"{meta_path}: catalog_registry[{index}] missing catalog_file")
            continue
        if catalog_file in registry:
            errors.append(f"{meta_path}: duplicate catalog_registry entry {catalog_file!r}")
            continue
        registry[catalog_file] = entry
    return registry, protected, errors


def _validate_strict_schema_file(schema_path: Path, label: str) -> list[str]:
    """Confirm a catalog schema file exists and declares Draft 2020-12 strict validation."""
    if not schema_path.is_file():
        return [f"{label}: schema file missing ({schema_path})"]
    try:
        schema = load_schema(schema_path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return [f"{label}: invalid JSON schema ({schema_path}): {exc}"]
    errors: list[str] = []
    if schema.get("$schema") != "https://json-schema.org/draft/2020-12/schema":
        errors.append(f"{label}: schema requires Draft 2020-12 $schema declaration")
    if schema.get("additionalProperties") is not False:
        errors.append(f"{label}: schema requires additionalProperties=false at root")
    return errors


def _check_text_hygiene(label: str, payload: Any) -> list[str]:
    """Run positive-framing, stateful-drift, and secret-scan checks on serialized JSON."""
    serialized = json.dumps(payload, sort_keys=True)
    errors: list[str] = []
    framing = negative_framing_detector(serialized)
    if framing:
        errors.append(f"{label}: negative framing hits {framing}")
    drift = stateful_drift_detector(serialized)
    if drift:
        errors.append(f"{label}: stateful drift hits {drift}")
    secrets = scan_text_for_secrets(serialized)
    if secrets:
        errors.append(f"{label}: secret scan hits {secrets}")
    return errors


def _check_catalog_onboarding_ownership(
    record: Mapping[str, Any],
    registry: Mapping[str, Mapping[str, Any]],
    *,
    label: str,
) -> list[str]:
    """Check filename hygiene and single-responsibility collection ownership."""
    errors: list[str] = []
    catalog_file = str(record.get("catalog_file", "")).strip()
    if not catalog_file.endswith(".json") or "/" in catalog_file or "\\" in catalog_file:
        errors.append(f"{label}: catalog_file must be a single .json filename under catalogs/")

    if catalog_file in registry:
        errors.append(f"{label}: catalog_file {catalog_file!r} already registered")

    collection_key = record.get("collection_key")
    if isinstance(collection_key, str) and collection_key.strip():
        owner = next(
            (
                name
                for name, existing in registry.items()
                if existing.get("collection_key") == collection_key.strip()
            ),
            None,
        )
        if owner is not None:
            errors.append(
                f"{label}: collection_key {collection_key!r} already owned by {owner!r}"
            )
    return errors


def validate_catalog_onboarding_record(
    record: Any,
    *,
    base_dir: Path = Path("."),
    meta_path: Path | None = None,
    schema_path: Path | None = None,
) -> dict[str, Any]:
    """Deterministically validate a new catalog onboarding record ahead of admission."""
    onboarding_schema_path = schema_path or (base_dir / CATALOG_ONBOARDING_SCHEMA_PATH)
    schema_errors = validate_payload(record, load_schema(onboarding_schema_path))
    if schema_errors or not isinstance(record, Mapping):
        return {"status": "blocked", "errors": schema_errors, "checks_passed": []}

    resolved_meta = meta_path or (base_dir / META_CATALOG_PATH)
    registry, protected_classes, reg_errors = load_catalog_registry(resolved_meta)
    catalog_file = str(record["catalog_file"]).strip()
    label = f"catalog_onboarding ({catalog_file})"
    errors = list(reg_errors)
    errors.extend(_check_catalog_onboarding_ownership(record, registry, label=label))

    retention_class = str(record.get("retention_class", "")).strip()
    if retention_class in protected_classes and record.get("allow_retirement") is not False:
        errors.append(
            f"{label}: protected retention_class {retention_class!r} requires allow_retirement=false"
        )

    target_schema_ref = str(record.get("schema_path", "")).strip()
    if not target_schema_ref.startswith("catalogs/schemas/"):
        errors.append(f"{label}: schema_path must reside under catalogs/schemas/")
    elif (base_dir / target_schema_ref).is_file():
        errors.extend(_validate_strict_schema_file(base_dir / target_schema_ref, label))

    errors.extend(_check_text_hygiene(label, record))
    if errors:
        return {"status": "blocked", "errors": errors, "checks_passed": []}
    return {
        "status": "validated",
        "errors": [],
        "checks_passed": [
            "onboarding_schema_valid",
            "retention_protection_verified",
            "ownership_unique",
            "positive_framing_and_secret_scan",
        ],
    }


def _check_entry_cross_catalog(  # noqa: PLR0913
    check_name: str,
    *,
    target_catalog: str,
    entry_payload: Mapping[str, Any],
    existing_entries: Sequence[Mapping[str, Any]],
    target_status: str,
    base_dir: Path,
) -> list[str]:
    """Run one registered cross-catalog onboarding check for a candidate entry."""
    if check_name == "model_activation_gate" and target_catalog == "models.json":
        return _check_candidate_model_entry(
            entry_payload,
            existing_entries,
            target_status=target_status,
            base_dir=base_dir,
        )
    if check_name == "harness_topology_parity":
        return _check_candidate_topology_parity(
            target_catalog,
            entry_payload,
            base_dir=base_dir,
        )
    if check_name == "skill_contracts_check" and target_catalog == "skills.json":
        return validate_inline_skill_entry(entry_payload, base_dir=base_dir)
    if check_name == "tool_gate_cross_ref" and target_catalog == "gates.json":
        return _check_candidate_gate_tool_ref(entry_payload, base_dir=base_dir)
    return []


def _index_harness_privacy(harnesses_data: Mapping[str, Any]) -> dict[str, set[str]]:
    """Map each harness_type to its allowed privacy tier set."""
    harness_privacy: dict[str, set[str]] = {}
    for item in harnesses_data.get("harnesses", []):
        if isinstance(item, Mapping) and isinstance(item.get("harness_type"), str):
            tiers = item.get("allowed_privacy_tiers", [])
            if isinstance(tiers, list):
                harness_privacy.setdefault(item["harness_type"].strip(), set()).update(
                    str(tier).strip() for tier in tiers if isinstance(tier, str)
                )
    return harness_privacy


def _check_candidate_model_entry(
    entry_payload: Mapping[str, Any],
    existing_entries: Sequence[Mapping[str, Any]],
    *,
    target_status: str,
    base_dir: Path,
) -> list[str]:
    """Run model readiness and acyclic fallback-chain checks on a candidate model entry."""
    secrets_data, sec_err = _read_json_dict(base_dir / "catalogs" / "secrets.json")
    harnesses_data, har_err = _read_json_dict(base_dir / "catalogs" / "harnesses.json")
    if sec_err or har_err or secrets_data is None or harnesses_data is None:
        return [err for err in (sec_err, har_err) if err is not None]

    secret_adapters = {
        str(item["id"]).strip(): item
        for item in secrets_data.get("adapters", [])
        if isinstance(item, Mapping) and isinstance(item.get("id"), str) and item["id"].strip()
    }
    errors = check_model_slot_readiness(
        entry_payload,
        secret_adapters_by_id=secret_adapters,
        harness_privacy_by_type=_index_harness_privacy(harnesses_data),
        require_active_readiness=(target_status == "active"),
    )
    errors.extend(find_fallback_chain_issues([*existing_entries, entry_payload]))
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


def _check_candidate_gate_tool_ref(
    entry_payload: Mapping[str, Any],
    *,
    base_dir: Path,
) -> list[str]:
    """Verify an optional tool_id on a candidate gate exists in catalogs/tools.json."""
    tool_id = entry_payload.get("tool_id")
    if not isinstance(tool_id, str) or not tool_id.strip():
        return []
    tools_data, err = _read_json_dict(base_dir / "catalogs" / "tools.json")
    if err is not None or tools_data is None:
        return [err or "tools catalog unavailable"]
    known_tools = {
        str(item.get("tool_id", "")).strip()
        for item in tools_data.get("tools", [])
        if isinstance(item, Mapping)
    }
    if tool_id.strip() not in known_tools:
        return [f"candidate gate references unknown tool_id {tool_id!r}"]
    return []


def _check_candidate_required_and_unique(  # noqa: PLR0913
    entry_payload: Mapping[str, Any],
    *,
    id_field: str,
    entry_id: str,
    target_status: str,
    reqs: Mapping[str, Any],
    existing_entries: Sequence[Mapping[str, Any]],
    label: str,
) -> list[str]:
    """Validate candidate entry ID alignment, status alignment, required fields, and uniqueness."""
    errors: list[str] = []
    if str(entry_payload.get(id_field, "")).strip() != entry_id:
        errors.append(f"{label}: entry_payload[{id_field!r}] must match entry_id {entry_id!r}")
    if "status" in entry_payload and str(entry_payload.get("status", "")).strip() != target_status:
        errors.append(
            f"{label}: entry_payload['status'] must match target_status {target_status!r}"
        )
    for field_name in reqs.get("required_fields", []):
        if field_name not in entry_payload:
            errors.append(f"{label}: missing required entry field {field_name!r}")
    existing_ids = {str(item.get(id_field, "")).strip() for item in existing_entries}
    if reqs.get("require_unique_id", True) and entry_id in existing_ids:
        errors.append(f"{label}: duplicate {id_field} {entry_id!r} already exists in catalog")
    return errors


def _validate_candidate_against_target_catalog(  # noqa: PLR0913
    record: Mapping[str, Any],
    reg_entry: Mapping[str, Any],
    *,
    target_data: Mapping[str, Any],
    base_dir: Path,
    label: str,
) -> list[str]:
    """Validate candidate entry schema, unique ID, required fields, hygiene, and cross checks."""
    collection_key = reg_entry.get("collection_key")
    id_field = reg_entry.get("entry_id_field")
    if not isinstance(collection_key, str) or not isinstance(id_field, str):
        return [f"{label}: target catalog lacks collection_key or entry_id_field"]

    entry_payload = record["entry_payload"]
    entry_id = str(record["entry_id"]).strip()
    target_status = str(record["target_status"]).strip()
    reqs = reg_entry.get("entry_onboarding_requirements", {})
    existing_raw = target_data.get(collection_key, [])
    existing_entries = [item for item in existing_raw if isinstance(item, Mapping)]

    errors = _check_candidate_required_and_unique(
        entry_payload,
        id_field=id_field,
        entry_id=entry_id,
        target_status=target_status,
        reqs=reqs,
        existing_entries=existing_entries,
        label=label,
    )
    target_schema_path = base_dir / str(reg_entry["schema_path"])
    errors.extend(
        validate_payload({collection_key: [entry_payload]}, load_schema(target_schema_path))
    )
    errors.extend(_check_text_hygiene(label, entry_payload))

    target_catalog = str(record["target_catalog"]).strip()
    for check_name in reqs.get("cross_catalog_checks", []):
        errors.extend(
            _check_entry_cross_catalog(
                str(check_name),
                target_catalog=target_catalog,
                entry_payload=entry_payload,
                existing_entries=existing_entries,
                target_status=target_status,
                base_dir=base_dir,
            )
        )
    return errors


def validate_catalog_entry_onboarding(
    record: Any,
    *,
    base_dir: Path = Path("."),
    meta_path: Path | None = None,
    schema_path: Path | None = None,
) -> dict[str, Any]:
    """Deterministically validate an individual candidate catalog entry ahead of activation."""
    entry_schema_path = schema_path or (base_dir / CATALOG_ENTRY_ONBOARDING_SCHEMA_PATH)
    schema_errors = validate_payload(record, load_schema(entry_schema_path))
    if schema_errors or not isinstance(record, Mapping):
        return {"status": "blocked", "errors": schema_errors, "checks_passed": []}

    resolved_meta = meta_path or (base_dir / META_CATALOG_PATH)
    registry, _protected, reg_errors = load_catalog_registry(resolved_meta)
    if reg_errors:
        return {"status": "blocked", "errors": reg_errors, "checks_passed": []}

    target_catalog = str(record["target_catalog"]).strip()
    reg_entry = registry.get(target_catalog)
    if reg_entry is None:
        return {
            "status": "blocked",
            "errors": [f"entry_onboarding: unregistered target_catalog {target_catalog!r}"],
            "checks_passed": [],
        }

    target_data, read_err = _read_json_dict(base_dir / "catalogs" / target_catalog)
    if read_err is not None or target_data is None:
        return {
            "status": "blocked",
            "errors": [read_err or f"unable to read {target_catalog}"],
            "checks_passed": [],
        }

    label = f"entry_onboarding ({target_catalog}:{record['entry_id']})"
    errors = _validate_candidate_against_target_catalog(
        record,
        reg_entry,
        target_data=target_data,
        base_dir=base_dir,
        label=label,
    )
    if errors:
        return {"status": "blocked", "errors": errors, "checks_passed": []}
    return {
        "status": "validated",
        "errors": [],
        "checks_passed": [
            "entry_onboarding_schema_valid",
            "target_catalog_schema_valid",
            "unique_entry_id",
            "positive_framing_and_secret_scan",
            "cross_catalog_checks_passed",
        ],
    }


def validate_catalog_curation_action(
    action_payload: Mapping[str, Any],
    *,
    base_dir: Path = Path("."),
    meta_path: Path | None = None,
) -> dict[str, Any]:
    """Enforce long-term retention protection and split-plan requirements on curation actions."""
    resolved_meta = meta_path or (base_dir / META_CATALOG_PATH)
    registry, protected_classes, reg_errors = load_catalog_registry(resolved_meta)
    if reg_errors:
        return {"status": "blocked", "retention_protected": True, "errors": reg_errors}

    catalog_file = str(action_payload.get("catalog_file", "")).strip()
    action = str(action_payload.get("action", "")).strip()
    reg_entry = registry.get(catalog_file)
    if reg_entry is None:
        return {
            "status": "blocked",
            "retention_protected": True,
            "errors": [f"curation_action: unregistered catalog {catalog_file!r}"],
        }

    retention_class = str(reg_entry.get("retention_class", "")).strip()
    allow_retirement = reg_entry.get("allow_retirement") is True
    is_protected = retention_class in protected_classes or not allow_retirement

    if action in {"retire", "remove"}:
        if is_protected:
            return {
                "status": "blocked",
                "retention_protected": True,
                "errors": [
                    f"curation_action ({catalog_file}): retention_class {retention_class!r} "
                    "protects long-term catalogs from retirement or removal"
                ],
            }
        return {"status": "allowed", "retention_protected": False, "errors": []}

    if action in {"split", "archive_completed"}:
        policy = reg_entry.get("curation_policy", {})
        strategy = str(policy.get("split_strategy", "keep_unified")).strip()
        note = policy.get("split_plan_note")
        if strategy == "keep_unified" or not isinstance(note, str) or not note.strip():
            return {
                "status": "blocked",
                "retention_protected": is_protected,
                "errors": [
                    f"curation_action ({catalog_file}): {action} requires split_strategy "
                    "and split_plan_note in catalogs/meta.json"
                ],
            }
        return {"status": "allowed", "retention_protected": is_protected, "errors": []}

    return {
        "status": "blocked",
        "retention_protected": is_protected,
        "errors": [f"curation_action ({catalog_file}): unsupported action {action!r}"],
    }


def _load_gates_schema_map(gates_path: Path) -> dict[str, str]:
    """Load catalog_integrity_check schema_map from catalogs/gates.json."""
    data, err = _read_json_dict(gates_path)
    if err is not None or data is None:
        return {}
    for gate in data.get("gates", []):
        if isinstance(gate, Mapping) and gate.get("check_id") == "catalog_integrity_check":
            raw_map = gate.get("schema_map")
            if isinstance(raw_map, Mapping):
                return {str(k): str(v) for k, v in raw_map.items()}
    return {}


def _check_unique_catalog_ids(
    catalog_file: str,
    entries: Sequence[Any],
    id_field: str,
) -> list[str]:
    """Return duplicate entry ID diagnostics for one catalog array."""
    seen: set[str] = set()
    errors: list[str] = []
    for item in entries:
        if not isinstance(item, Mapping):
            continue
        raw_id = item.get(id_field)
        if not isinstance(raw_id, str) or not raw_id.strip():
            continue
        cleaned = raw_id.strip()
        if cleaned in seen:
            errors.append(f"{catalog_file}: duplicate {id_field} {cleaned!r}")
        else:
            seen.add(cleaned)
    return errors


def _evaluate_curation_size_bounds(
    catalog_file: str,
    *,
    lines: int,
    entry_count: int,
    curation: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, list[str]]:
    """Evaluate catalog size thresholds and confirm oversized catalogs declare split metadata."""
    max_lines = int(curation.get("max_recommended_lines", 600))
    max_entries = int(curation.get("max_recommended_entries", 30))
    if lines <= max_lines and entry_count <= max_entries:
        return None, []
    strategy = str(curation.get("split_strategy", "keep_unified")).strip()
    note = curation.get("split_plan_note")
    info = {
        "catalog_file": catalog_file,
        "lines": lines,
        "max_recommended_lines": max_lines,
        "entries": entry_count,
        "max_recommended_entries": max_entries,
        "split_strategy": strategy,
        "split_plan_note": note,
    }
    if strategy == "keep_unified" or not isinstance(note, str) or not note.strip():
        return info, [
            f"{catalog_file}: exceeds curation bounds (lines={lines}/{max_lines}, "
            f"entries={entry_count}/{max_entries}) without split_strategy and split_plan_note"
        ]
    return info, []


def _audit_single_registered_catalog(  # noqa: PLR0913
    catalog_file: str,
    reg_entry: Mapping[str, Any],
    *,
    registry: Mapping[str, Mapping[str, Any]],
    protected_classes: set[str],
    schema_map: Mapping[str, str],
    base_dir: Path,
) -> tuple[list[str], dict[str, Any] | None, dict[str, Any]]:
    """Audit schema parity, retention rules, unique IDs, and curation bounds for one catalog."""
    errors: list[str] = []
    retention_class = str(reg_entry.get("retention_class", "")).strip()
    if retention_class in protected_classes and reg_entry.get("allow_retirement") is not False:
        errors.append(
            f"{catalog_file}: protected retention_class {retention_class!r} requires "
            "allow_retirement=false"
        )

    expected_schema = str(reg_entry.get("schema_path", "")).strip()
    if schema_map and schema_map.get(catalog_file) != expected_schema:
        errors.append(
            f"{catalog_file}: meta.json schema_path {expected_schema!r} differs from "
            f"gates.json schema_map {schema_map.get(catalog_file)!r}"
        )
    errors.extend(_validate_strict_schema_file(base_dir / expected_schema, catalog_file))

    curation = reg_entry.get("curation_policy", {})
    for target in curation.get("overlap_watch_targets", []):
        if str(target).strip() not in registry:
            errors.append(f"{catalog_file}: overlap_watch_target {target!r} unregistered")

    cat_path = base_dir / "catalogs" / catalog_file
    data, read_err = _read_json_dict(cat_path)
    if read_err is not None or data is None:
        return [*errors, read_err or f"missing {cat_path}"], None, {"catalog_file": catalog_file}

    lines = len(cat_path.read_text(encoding="utf-8").splitlines())
    collection_key = reg_entry.get("collection_key")
    id_field = reg_entry.get("entry_id_field")
    entries = data.get(collection_key, []) if isinstance(collection_key, str) else []
    entry_count = len(entries) if isinstance(entries, list) else 0
    if isinstance(id_field, str) and isinstance(entries, list):
        errors.extend(_check_unique_catalog_ids(catalog_file, entries, id_field))

    oversized_info, size_errors = _evaluate_curation_size_bounds(
        catalog_file,
        lines=lines,
        entry_count=entry_count,
        curation=curation,
    )
    errors.extend(size_errors)
    metrics = {
        "catalog_file": catalog_file,
        "retention_class": retention_class,
        "lines": lines,
        "entries": entry_count,
    }
    return errors, oversized_info, metrics


def audit_catalog_hygiene(
    base_dir: Path = Path("."),
    *,
    meta_path: Path | None = None,
    gates_path: Path | None = None,
) -> dict[str, Any]:
    """Audit catalog registry completeness, retention protection, unique IDs, and curation bounds."""
    resolved_meta = meta_path or (base_dir / META_CATALOG_PATH)
    resolved_gates = gates_path or (base_dir / GATES_CATALOG_PATH)
    registry, protected_classes, errors = load_catalog_registry(resolved_meta)
    schema_map = _load_gates_schema_map(resolved_gates)

    catalogs_dir = base_dir / "catalogs"
    disk_files = sorted(path.name for path in catalogs_dir.glob("*.json")) if catalogs_dir.is_dir() else []
    for filename in disk_files:
        if filename not in registry:
            errors.append(f"unregistered catalog file absent from catalogs/meta.json: {filename}")

    oversized: list[dict[str, Any]] = []
    protected_catalogs: list[str] = []
    metrics: list[dict[str, Any]] = []
    for catalog_file in sorted(registry):
        reg_entry = registry[catalog_file]
        if str(reg_entry.get("retention_class", "")).strip() in protected_classes:
            protected_catalogs.append(catalog_file)
        cat_errors, oversized_info, cat_metrics = _audit_single_registered_catalog(
            catalog_file,
            reg_entry,
            registry=registry,
            protected_classes=protected_classes,
            schema_map=schema_map,
            base_dir=base_dir,
        )
        errors.extend(cat_errors)
        if oversized_info is not None:
            oversized.append(oversized_info)
        metrics.append(cat_metrics)

    return {
        "errors": errors,
        "oversized_catalogs": oversized,
        "protected_catalogs": protected_catalogs,
        "catalog_metrics": metrics,
    }
