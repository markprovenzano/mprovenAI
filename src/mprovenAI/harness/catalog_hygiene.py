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
    validate_secret_ref,
)
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.runtime_policy import validate_roadmap_prioritization_policy
from mprovenAI.harness.skills import load_check_selection_policy, validate_inline_skill_entry
from mprovenAI.harness.validate import load_schema, validate_payload

META_CATALOG_PATH = Path("catalogs/meta.json")
GATES_CATALOG_PATH = Path("catalogs/gates.json")
HARNESSES_CATALOG_PATH = Path("catalogs/harnesses.json")
LOOP_TOPOLOGIES_CATALOG_PATH = Path("catalogs/loop_topologies.json")
ROADMAP_CATALOG_PATH = Path("catalogs/roadmap.json")
ROADMAP_COMPLETED_CATALOG_PATH = Path("catalogs/roadmap_completed.json")
ROADMAP_SCHEMA_PATH = Path("catalogs/schemas/roadmap.json")
ROADMAP_COMPLETED_SCHEMA_PATH = Path("catalogs/schemas/roadmap_completed.json")
CATALOG_ONBOARDING_SCHEMA_PATH = Path("catalogs/schemas/catalog_onboarding.json")
CATALOG_ENTRY_ONBOARDING_SCHEMA_PATH = Path("catalogs/schemas/catalog_entry_onboarding.json")

DEFAULT_ROADMAP_ARCHIVE_POLICY: dict[str, Any] = {
    "active_catalog_path": "catalogs/roadmap.json",
    "completed_catalog_path": "catalogs/roadmap_completed.json",
    "active_schema_path": "catalogs/schemas/roadmap.json",
    "completed_schema_path": "catalogs/schemas/roadmap_completed.json",
    "active_collection_key": "slices",
    "completed_collection_key": "completed_slices",
    "entry_id_field": "slice_id",
    "completed_status_value": "completed",
    "required_completed_entries": [],
}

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
            errors.append(f"{label}: collection_key {collection_key!r} already owned by {owner!r}")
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
            f"{label}: protected retention_class {retention_class!r} "
            "requires allow_retirement=false"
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
    extra_known_tools: set[str] | None = None,
) -> list[str]:
    """Run one registered cross-catalog onboarding check for a candidate entry."""
    errors: list[str] = []
    if check_name == "model_activation_gate" and target_catalog == "models.json":
        errors = _check_candidate_model_entry(
            entry_payload,
            existing_entries,
            target_status=target_status,
            base_dir=base_dir,
        )
    elif check_name == "harness_topology_parity":
        errors = _check_candidate_topology_parity(target_catalog, entry_payload, base_dir=base_dir)
    elif check_name == "skill_contracts_check" and target_catalog == "skills.json":
        errors = _check_candidate_skill_entry(
            entry_payload,
            base_dir=base_dir,
            extra_known_tools=extra_known_tools,
        )
    elif check_name == "tool_gate_cross_ref" and target_catalog == "gates.json":
        errors = _check_candidate_gate_tool_ref(entry_payload, base_dir=base_dir)
    elif check_name == "tool_onboarding_check" and target_catalog == "tools.json":
        errors = _check_candidate_tool_entry(
            entry_payload,
            target_status=target_status,
            base_dir=base_dir,
        )
    elif check_name == "secret_adapter_onboarding_check" and target_catalog == "secrets.json":
        errors = _check_candidate_secret_adapter_entry(entry_payload)
    elif check_name == "roadmap_archiving_hygiene" and target_catalog in {
        "roadmap.json",
        "roadmap_completed.json",
    }:
        errors = _check_candidate_roadmap_entry(
            target_catalog,
            entry_payload,
            target_status=target_status,
            base_dir=base_dir,
        )
    elif check_name == "onboarding_preset_check" and target_catalog == "onboarding_presets.json":
        errors = _check_candidate_onboarding_preset_entry(entry_payload, base_dir=base_dir)
    elif check_name == "catalog_normalization_check":
        errors = _check_candidate_companion_entry(target_catalog, entry_payload, base_dir=base_dir)
    return errors


def _load_secret_adapters_map(base_dir: Path) -> tuple[dict[str, Mapping[str, Any]], list[str]]:
    """Load cataloged secret adapters keyed by ``id`` from ``catalogs/secrets.json``."""
    secrets_data, sec_err = _read_json_dict(base_dir / "catalogs" / "secrets.json")
    if sec_err is not None or secrets_data is None:
        return {}, [sec_err or "secrets catalog unavailable"]
    adapters = {
        str(item["id"]).strip(): item
        for item in secrets_data.get("adapters", [])
        if isinstance(item, Mapping) and isinstance(item.get("id"), str) and item["id"].strip()
    }
    return adapters, []


def _check_candidate_skill_entry(
    entry_payload: Mapping[str, Any],
    *,
    base_dir: Path,
    extra_known_tools: set[str] | None = None,
) -> list[str]:
    """Validate an inline candidate skill and verify any declared ``required_tools`` exist."""
    errors = validate_inline_skill_entry(entry_payload, base_dir=base_dir)
    req_tools = entry_payload.get("required_tools")
    if not isinstance(req_tools, list) or not req_tools:
        return errors
    tools_data, err = _read_json_dict(base_dir / "catalogs" / "tools.json")
    if err is not None or tools_data is None:
        return [*errors, err or "tools catalog unavailable"]
    known_tools = {
        str(item.get("tool_id", "")).strip()
        for item in tools_data.get("tools", [])
        if isinstance(item, Mapping)
    }
    if extra_known_tools:
        known_tools |= extra_known_tools
    for tool_id in req_tools:
        cleaned = str(tool_id).strip()
        if cleaned and cleaned not in known_tools:
            errors.append(f"candidate skill references unknown required_tool {cleaned!r}")
    return errors


def _check_candidate_tool_entry(
    entry_payload: Mapping[str, Any],
    *,
    target_status: str,
    base_dir: Path,
) -> list[str]:
    """Validate MCP binding, schema objects, and optional ``secret://`` ref on a candidate tool."""
    tool_id = str(entry_payload.get("tool_id", "")).strip() or "<missing_tool_id>"
    errors: list[str] = []
    if entry_payload.get("adapter_type") == "mcp_server":
        mcp_server = entry_payload.get("mcp_server")
        if not isinstance(mcp_server, str) or not mcp_server.strip():
            errors.append(
                f"tool {tool_id!r}: mcp_server adapter_type requires non-blank mcp_server"
            )
    for schema_key in ("input_schema", "output_schema"):
        schema_obj = entry_payload.get(schema_key)
        if not isinstance(schema_obj, Mapping) or "type" not in schema_obj:
            errors.append(f"tool {tool_id!r}: {schema_key} requires a JSON Schema 'type' field")

    secret_ref = entry_payload.get("secret_ref")
    if secret_ref is None:
        return errors
    adapter_id, ref_err = validate_secret_ref(secret_ref)
    if ref_err is not None or adapter_id is None:
        return [*errors, f"tool {tool_id!r}: {ref_err}"]
    adapters, sec_errs = _load_secret_adapters_map(base_dir)
    if sec_errs:
        return [*errors, *sec_errs]
    adapter_entry = adapters.get(adapter_id)
    if adapter_entry is None:
        errors.append(
            f"tool {tool_id!r}: secret_ref adapter {adapter_id!r} absent from secrets.json"
        )
    elif target_status == "active" and adapter_entry.get("status") != "active":
        errors.append(
            f"tool {tool_id!r}: active tool references non-active secret adapter {adapter_id!r}"
        )
    return errors


def _check_candidate_secret_adapter_entry(entry_payload: Mapping[str, Any]) -> list[str]:
    """Validate URI scheme, allowed environments, and guided setup template on a secret adapter."""
    adapter_id = str(entry_payload.get("id", "")).strip() or "<missing_adapter_id>"
    errors: list[str] = []
    ref_scheme = str(entry_payload.get("ref_scheme", "secret://")).strip()
    if ref_scheme != "secret://":
        errors.append(f"secret_adapter {adapter_id!r}: ref_scheme must equal 'secret://'")
    allowed_envs = entry_payload.get("allowed_environments")
    if not isinstance(allowed_envs, list) or not allowed_envs:
        errors.append(f"secret_adapter {adapter_id!r}: allowed_environments must be non-empty")
    guidance = entry_payload.get("onboarding_guidance")
    if isinstance(guidance, Mapping):
        template = str(guidance.get("ref_template", "")).strip()
        expected_prefix = f"secret://{adapter_id}/"
        if not template.startswith(expected_prefix):
            errors.append(
                f"secret_adapter {adapter_id!r}: ref_template must start with {expected_prefix!r}"
            )
    return errors


def _check_candidate_onboarding_preset_entry(
    entry_payload: Mapping[str, Any],
    *,
    base_dir: Path,
) -> list[str]:
    """Validate cross-catalog references and non-sensitive input rules on an onboarding preset."""
    pid = str(entry_payload.get("preset_id", "")).strip() or "<missing_preset_id>"
    errors: list[str] = []
    for spec in entry_payload.get("required_user_inputs", []):
        if isinstance(spec, Mapping) and spec.get("sensitive") is not False:
            errors.append(
                f"preset {pid!r}: input {spec.get('field_name')!r} requires sensitive=false"
            )

    policy, _skill_id, _pol_errs = load_check_selection_policy(
        base_dir / "catalogs" / "skills.json"
    )
    profile_id = str(entry_payload.get("verification_profile_id", "")).strip()
    if isinstance(policy, Mapping) and profile_id:
        known_profiles = {
            str(item.get("profile_id", "")).strip()
            for item in policy.get("profiles", [])
            if isinstance(item, Mapping)
        }
        if known_profiles and profile_id not in known_profiles:
            errors.append(f"preset {pid!r}: unknown verification_profile_id {profile_id!r}")

    secret_defaults = entry_payload.get("secret_setup_defaults")
    if isinstance(secret_defaults, Mapping):
        default_adapter = str(secret_defaults.get("default_adapter_id", "")).strip()
        adapters, sec_errs = _load_secret_adapters_map(base_dir)
        if not sec_errs and default_adapter and default_adapter not in adapters:
            errors.append(
                f"preset {pid!r}: default_adapter_id {default_adapter!r} absent from secrets.json"
            )
    return errors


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


def _check_candidate_roadmap_entry(
    target_catalog: str,
    entry_payload: Mapping[str, Any],
    *,
    target_status: str,
    base_dir: Path,
) -> list[str]:
    """Enforce active-vs-completed roadmap placement and cross-store slice ID uniqueness."""
    errors: list[str] = []
    slice_id = str(entry_payload.get("slice_id", "")).strip()
    if target_catalog == "roadmap.json":
        if target_status == "completed" or entry_payload.get("status") == "completed":
            errors.append(
                f"roadmap.json ({slice_id}): completed slices belong in "
                "catalogs/roadmap_completed.json"
            )
        companion_path = base_dir / ROADMAP_COMPLETED_CATALOG_PATH
        companion_key = "completed_slices"
    else:
        if target_status != "completed" or entry_payload.get("status") != "completed":
            errors.append(
                f"roadmap_completed.json ({slice_id}): archive entries require status='completed'"
            )
        pr_ref = entry_payload.get("pr_ref")
        if not isinstance(pr_ref, str) or not pr_ref.strip():
            errors.append(f"roadmap_completed.json ({slice_id}): archive entries require pr_ref")
        companion_path = base_dir / ROADMAP_CATALOG_PATH
        companion_key = "slices"

    companion_data, read_err = _read_json_dict(companion_path)
    if read_err is not None or companion_data is None:
        return [*errors, read_err or f"companion roadmap missing: {companion_path}"]
    companion_ids = {
        str(item.get("slice_id", "")).strip()
        for item in companion_data.get(companion_key, [])
        if isinstance(item, Mapping)
    }
    if slice_id and slice_id in companion_ids:
        errors.append(
            f"{target_catalog} ({slice_id}): duplicate slice_id already present in "
            f"{companion_path.name}"
        )
    return errors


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


def _validate_secret_setup_adapter(
    secret_setup: Mapping[str, Any],
    adapter_id: str,
    *,
    base_dir: Path,
    label: str,
) -> list[str]:
    """Verify ``secret_setup`` adapter alignment, catalog membership, and environment access."""
    errors: list[str] = []
    declared_adapter = secret_setup.get("adapter_id")
    if isinstance(declared_adapter, str) and declared_adapter.strip() != adapter_id:
        errors.append(
            f"{label}: secret_setup.adapter_id {declared_adapter!r} differs from URI {adapter_id!r}"
        )
    adapters, sec_errs = _load_secret_adapters_map(base_dir)
    if sec_errs:
        return [*errors, *sec_errs]
    adapter_entry = adapters.get(adapter_id)
    if adapter_entry is None:
        return [*errors, f"{label}: secret_setup adapter {adapter_id!r} absent from secrets.json"]

    allowed_envs = adapter_entry.get("allowed_environments", [])
    target_envs = secret_setup.get("target_environments", [])
    if isinstance(allowed_envs, list) and isinstance(target_envs, list):
        for env_name in target_envs:
            if str(env_name).strip() not in allowed_envs:
                errors.append(
                    f"{label}: secret adapter {adapter_id!r} excludes environment {env_name!r}"
                )
    return errors


def _validate_secret_setup_metadata(
    record: Mapping[str, Any],
    entry_payload: Mapping[str, Any],
    *,
    base_dir: Path,
    label: str,
) -> list[str]:
    """Validate optional guided ``secret_setup`` metadata without touching raw credentials."""
    secret_setup = record.get("secret_setup")
    if not isinstance(secret_setup, Mapping):
        return []
    errors: list[str] = []
    if secret_setup.get("external_store_confirmed") is not True:
        errors.append(f"{label}: secret_setup requires external_store_confirmed=true")
    if secret_setup.get("redaction_verified") is not True:
        errors.append(f"{label}: secret_setup requires redaction_verified=true")

    setup_ref = secret_setup.get("secret_ref")
    payload_ref = entry_payload.get("secret_ref")
    if isinstance(payload_ref, str) and payload_ref.strip() and setup_ref != payload_ref:
        errors.append(f"{label}: secret_setup.secret_ref must match entry_payload.secret_ref")
    if setup_ref is None:
        return errors

    adapter_id, ref_err = validate_secret_ref(setup_ref)
    if ref_err is not None or adapter_id is None:
        return [*errors, f"{label}: secret_setup {ref_err}"]
    return [
        *errors,
        *_validate_secret_setup_adapter(secret_setup, adapter_id, base_dir=base_dir, label=label),
    ]


def _validate_candidate_against_target_catalog(  # noqa: PLR0913
    record: Mapping[str, Any],
    reg_entry: Mapping[str, Any],
    *,
    target_data: Mapping[str, Any],
    base_dir: Path,
    label: str,
    extra_existing_entries: Sequence[Mapping[str, Any]] = (),
    extra_known_tools: set[str] | None = None,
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
    combined_existing = [*existing_entries, *extra_existing_entries]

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
    candidate_doc = {**target_data, collection_key: [entry_payload]}
    errors.extend(validate_payload(candidate_doc, load_schema(target_schema_path)))
    errors.extend(_check_text_hygiene(label, record))
    errors.extend(
        _validate_secret_setup_metadata(record, entry_payload, base_dir=base_dir, label=label)
    )

    target_catalog = str(record["target_catalog"]).strip()
    for check_name in reqs.get("cross_catalog_checks", []):
        errors.extend(
            _check_entry_cross_catalog(
                str(check_name),
                target_catalog=target_catalog,
                entry_payload=entry_payload,
                existing_entries=combined_existing,
                target_status=target_status,
                base_dir=base_dir,
                extra_known_tools=extra_known_tools,
            )
        )
    return errors


def _validate_single_onboarding_entry(  # noqa: PLR0913
    record: Any,
    *,
    base_dir: Path,
    meta_path: Path | None,
    schema_path: Path | None,
    extra_entries_by_catalog: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    extra_known_tools: set[str] | None = None,
) -> dict[str, Any]:
    """Validate one candidate onboarding record with optional batch context."""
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
    extra_existing = (
        list(extra_entries_by_catalog.get(target_catalog, ()))
        if isinstance(extra_entries_by_catalog, Mapping)
        else []
    )
    errors = _validate_candidate_against_target_catalog(
        record,
        reg_entry,
        target_data=target_data,
        base_dir=base_dir,
        label=label,
        extra_existing_entries=extra_existing,
        extra_known_tools=extra_known_tools,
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


def validate_catalog_entry_onboarding(
    record: Any,
    *,
    base_dir: Path = Path("."),
    meta_path: Path | None = None,
    schema_path: Path | None = None,
) -> dict[str, Any]:
    """Deterministically validate an individual candidate catalog entry ahead of activation."""
    return _validate_single_onboarding_entry(
        record,
        base_dir=base_dir,
        meta_path=meta_path,
        schema_path=schema_path,
    )


def _collect_batch_context(
    records: Sequence[Any],
) -> tuple[dict[str, list[Mapping[str, Any]]], set[str], list[str]]:
    """Collect batch sibling entries and detect duplicate (target_catalog, entry_id) keys."""
    by_catalog: dict[str, list[Mapping[str, Any]]] = {}
    batch_tools: set[str] = set()
    seen_pairs: set[tuple[str, str]] = set()
    dup_errors: list[str] = []
    for index, record in enumerate(records):
        if not isinstance(record, Mapping):
            continue
        catalog = str(record.get("target_catalog", "")).strip()
        entry_id = str(record.get("entry_id", "")).strip()
        payload = record.get("entry_payload")
        if catalog and entry_id:
            pair = (catalog, entry_id)
            if pair in seen_pairs:
                dup_errors.append(f"batch[{index}]: duplicate ({catalog}, {entry_id}) in batch")
            else:
                seen_pairs.add(pair)
        if catalog and isinstance(payload, Mapping):
            by_catalog.setdefault(catalog, []).append(payload)
            if catalog == "tools.json" and entry_id:
                batch_tools.add(entry_id)
    return by_catalog, batch_tools, dup_errors


def _sibling_entries_for_record(
    record: Any,
    by_catalog: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, list[Mapping[str, Any]]]:
    """Return batch sibling entries excluding the record's own payload."""
    if not isinstance(record, Mapping):
        return {}
    own_payload = record.get("entry_payload")
    return {
        cat: [item for item in items if item is not own_payload]
        for cat, items in by_catalog.items()
    }


def validate_catalog_entry_onboarding_batch(
    records: Sequence[Any],
    *,
    base_dir: Path = Path("."),
    meta_path: Path | None = None,
    schema_path: Path | None = None,
) -> dict[str, Any]:
    """Validate a multi-entry batch of candidate models, tools, skills, and secret adapters."""
    if not records:
        return {
            "status": "blocked",
            "validated_count": 0,
            "blocked_count": 0,
            "results": [],
            "errors": ["entry_onboarding_batch: records must be non-empty"],
        }

    by_catalog, batch_tools, batch_errors = _collect_batch_context(records)
    results: list[dict[str, Any]] = []
    validated_count = 0
    blocked_count = 0
    all_errors = list(batch_errors)

    for index, record in enumerate(records):
        is_map = isinstance(record, Mapping)
        catalog = str(record.get("target_catalog", "")).strip() if is_map else ""
        entry_id = str(record.get("entry_id", "")).strip() if is_map else ""
        outcome = _validate_single_onboarding_entry(
            record,
            base_dir=base_dir,
            meta_path=meta_path,
            schema_path=schema_path,
            extra_entries_by_catalog=_sibling_entries_for_record(record, by_catalog),
            extra_known_tools=batch_tools,
        )
        results.append({"index": index, "target_catalog": catalog, "entry_id": entry_id, **outcome})
        if outcome["status"] == "validated":
            validated_count += 1
        else:
            blocked_count += 1
            all_errors.extend(outcome["errors"])

    return {
        "status": "validated" if not all_errors else "blocked",
        "validated_count": validated_count,
        "blocked_count": blocked_count,
        "results": results,
        "errors": all_errors,
    }


def _evaluate_registered_curation_action(
    catalog_file: str,
    action: str,
    reg_entry: Mapping[str, Any],
    protected_classes: set[str],
) -> dict[str, Any]:
    """Evaluate retirement or split curation rules for a registered catalog entry."""
    retention_class = str(reg_entry.get("retention_class", "")).strip()
    is_protected = (
        retention_class in protected_classes or reg_entry.get("allow_retirement") is not True
    )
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
    return _evaluate_registered_curation_action(catalog_file, action, reg_entry, protected_classes)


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


def _audit_catalog_entries_hygiene(
    catalog_file: str,
    entries: Any,
    id_field: Any,
    base_dir: Path,
) -> list[str]:
    """Run unique-ID and preset cross-reference audits over loaded catalog entries."""
    if not isinstance(entries, list):
        return []
    errors: list[str] = []
    if isinstance(id_field, str):
        errors.extend(_check_unique_catalog_ids(catalog_file, entries, id_field))
    if catalog_file == "onboarding_presets.json":
        for preset in entries:
            if isinstance(preset, Mapping):
                errors.extend(_check_candidate_onboarding_preset_entry(preset, base_dir=base_dir))
    return errors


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
    entries = data.get(collection_key, []) if isinstance(collection_key, str) else []
    entry_count = len(entries) if isinstance(entries, list) else 0
    errors.extend(
        _audit_catalog_entries_hygiene(
            catalog_file,
            entries,
            reg_entry.get("entry_id_field"),
            base_dir,
        )
    )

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
    """Audit catalog registry, retention protection, unique IDs, and curation bounds."""
    resolved_meta = meta_path or (base_dir / META_CATALOG_PATH)
    resolved_gates = gates_path or (base_dir / GATES_CATALOG_PATH)
    registry, protected_classes, errors = load_catalog_registry(resolved_meta)
    schema_map = _load_gates_schema_map(resolved_gates)

    catalogs_dir = base_dir / "catalogs"
    disk_files = (
        sorted(path.name for path in catalogs_dir.glob("*.json")) if catalogs_dir.is_dir() else []
    )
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


def _read_slice_array(path: Path, key: str) -> tuple[list[dict[str, Any]], str | None]:
    """Defensively read one roadmap slice array from a JSON catalog file."""
    data, err = _read_json_dict(path)
    if err is not None or data is None:
        return [], err or f"missing catalog: {path}"
    raw = data.get(key)
    if not isinstance(raw, list):
        return [], f"{path}: missing or invalid {key!r} array"
    return [item for item in raw if isinstance(item, dict)], None


def load_roadmap_slices(
    base_dir: Path = Path("."),
    *,
    roadmap_path: Path | None = None,
    completed_roadmap_path: Path | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Defensively load forward active/planned slices and archived completed slices."""
    active_slices, active_err = _read_slice_array(
        roadmap_path or (base_dir / ROADMAP_CATALOG_PATH),
        "slices",
    )
    completed_slices, completed_err = _read_slice_array(
        completed_roadmap_path or (base_dir / ROADMAP_COMPLETED_CATALOG_PATH),
        "completed_slices",
    )
    errors = [err for err in (active_err, completed_err) if err is not None]
    if errors:
        return [], [], errors
    return active_slices, completed_slices, []


def _resolve_archive_policy(  # noqa: PLR0913
    base_dir: Path,
    *,
    archive_policy: Mapping[str, Any] | None,
    roadmap_path: Path | None,
    completed_roadmap_path: Path | None,
    roadmap_schema_path: Path | None,
    completed_schema_path: Path | None,
    required_completed_entries: Sequence[Mapping[str, Any]] | None,
) -> dict[str, Any]:
    """Merge caller overrides onto the declarative roadmap archive policy."""
    merged = {**DEFAULT_ROADMAP_ARCHIVE_POLICY, **(dict(archive_policy) if archive_policy else {})}
    return {
        "active_path": roadmap_path or (base_dir / str(merged["active_catalog_path"])),
        "completed_path": completed_roadmap_path
        or (base_dir / str(merged["completed_catalog_path"])),
        "active_schema": roadmap_schema_path or (base_dir / str(merged["active_schema_path"])),
        "completed_schema": completed_schema_path
        or (base_dir / str(merged["completed_schema_path"])),
        "active_key": str(merged["active_collection_key"]).strip(),
        "completed_key": str(merged["completed_collection_key"]).strip(),
        "id_field": str(merged["entry_id_field"]).strip(),
        "completed_status": str(merged["completed_status_value"]).strip(),
        "required_completed": (
            list(required_completed_entries)
            if required_completed_entries is not None
            else list(merged.get("required_completed_entries", []))
        ),
    }


def _load_and_validate_archive_store(
    catalog_path: Path,
    schema_path: Path,
    collection_key: str,
    label: str,
) -> tuple[list[Mapping[str, Any]], list[str]]:
    """Load one roadmap store, enforce strict Draft 2020-12 schema, and run text hygiene."""
    data, read_err = _read_json_dict(catalog_path)
    if read_err is not None or data is None:
        return [], [read_err or f"{label}: missing catalog {catalog_path}"]

    errors = _validate_strict_schema_file(schema_path, label)
    if not errors:
        schema_errs = validate_payload(data, load_schema(schema_path))
        if schema_errs:
            errors.append(f"{label}: schema errors={schema_errs}")
    errors.extend(_check_text_hygiene(label, data))

    raw_entries = data.get(collection_key)
    if not isinstance(raw_entries, list):
        errors.append(f"{label}: missing or invalid {collection_key!r} array")
        return [], errors
    entries = [item for item in raw_entries if isinstance(item, Mapping)]
    return entries, errors


def _index_and_check_archive_entries(
    entries: Sequence[Mapping[str, Any]],
    *,
    id_field: str,
    completed_status: str,
    expect_completed: bool,
    label: str,
) -> tuple[dict[str, Mapping[str, Any]], list[str]]:
    """Index entries by ID and enforce active-vs-completed status and PR provenance."""
    by_id: dict[str, Mapping[str, Any]] = {}
    errors: list[str] = []
    for index, entry in enumerate(entries):
        entry_id = str(entry.get(id_field, "")).strip()
        if not entry_id:
            errors.append(f"{label}[{index}]: missing {id_field}")
            continue
        if entry_id in by_id:
            errors.append(f"{label}: duplicate {id_field} {entry_id!r}")
            continue
        by_id[entry_id] = entry
        status = str(entry.get("status", "")).strip()
        if expect_completed:
            if status != completed_status:
                errors.append(
                    f"{label} ({entry_id}): archived entry status {status!r} must equal "
                    f"{completed_status!r}"
                )
            pr_ref = entry.get("pr_ref")
            if not isinstance(pr_ref, str) or not pr_ref.strip():
                errors.append(f"{label} ({entry_id}): archived entry requires non-blank pr_ref")
        elif status == completed_status:
            errors.append(
                f"{label} ({entry_id}): completed slice belongs in completed-roadmap archive"
            )
    return by_id, errors


def _check_cross_store_dependencies(
    active_by_id: Mapping[str, Mapping[str, Any]],
    completed_by_id: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Verify every slice dependency resolves cleanly across active and completed stores."""
    errors: list[str] = []
    all_ids = set(active_by_id) | set(completed_by_id)
    for store_label, entries_map in (
        ("roadmap.json", active_by_id),
        ("roadmap_completed.json", completed_by_id),
    ):
        for entry_id, entry in entries_map.items():
            raw_deps = entry.get("dependencies", [])
            if not isinstance(raw_deps, list):
                continue
            for dep in raw_deps:
                dep_id = str(dep).strip()
                if dep_id == entry_id:
                    errors.append(f"{store_label} ({entry_id}): self-dependency is invalid")
                elif dep_id not in all_ids:
                    errors.append(
                        f"{store_label} ({entry_id}): dependency {dep_id!r} absent from "
                        "active and completed roadmaps"
                    )
    return errors


def _check_required_completed_provenance(
    completed_by_id: Mapping[str, Mapping[str, Any]],
    required_entries: Sequence[Mapping[str, Any]],
    *,
    completed_status: str,
) -> list[str]:
    """Verify declaratively required completed entries exist with matching merged PR references."""
    errors: list[str] = []
    for req in required_entries:
        if not isinstance(req, Mapping):
            continue
        entry_id = str(req.get("entry_id", "")).strip()
        expected_pr = str(req.get("pr_ref", "")).strip()
        if not entry_id:
            continue
        archived = completed_by_id.get(entry_id)
        if archived is None:
            errors.append(
                f"roadmap_completed.json: required completed slice {entry_id!r} "
                f"({expected_pr}) absent from archive"
            )
            continue
        actual_status = str(archived.get("status", "")).strip()
        actual_pr = str(archived.get("pr_ref", "")).strip()
        if actual_status != completed_status or (expected_pr and actual_pr != expected_pr):
            errors.append(
                f"roadmap_completed.json ({entry_id}): expected status={completed_status!r} "
                f"pr_ref={expected_pr!r}, got status={actual_status!r} pr_ref={actual_pr!r}"
            )
    return errors


def _check_candidate_companion_entry(
    target_catalog: str,
    entry_payload: Mapping[str, Any],
    *,
    base_dir: Path,
) -> list[str]:
    """Validate foreign-key references for candidate model_capabilities or onboarding_profiles."""
    registry, _protected, reg_errs = load_catalog_registry(base_dir / META_CATALOG_PATH)
    if reg_errs:
        return reg_errs
    if target_catalog == "model_capabilities.json":
        model_id = str(entry_payload.get("model_id", "")).strip()
        model_ids = _load_catalog_entry_ids(base_dir, registry, "models.json")
        if model_id not in model_ids:
            return [f"model_capabilities.json: model_id {model_id!r} absent from models.json"]
        return []
    if target_catalog == "onboarding_profiles.json":
        ent_cat = str(entry_payload.get("entity_catalog", "")).strip()
        ent_id = str(entry_payload.get("entity_id", "")).strip()
        errors: list[str] = []
        if ent_cat not in registry:
            return [f"onboarding_profiles.json: unregistered entity_catalog {ent_cat!r}"]
        if ent_id not in _load_catalog_entry_ids(base_dir, registry, ent_cat):
            errors.append(f"onboarding_profiles.json: entity_id {ent_id!r} absent from {ent_cat}")
        if entry_payload.get("entity_kind") == "secret_adapter":
            tpl = str(entry_payload.get("ref_template", "")).strip()
            expected_prefix = f"secret://{ent_id}/"
            if not tpl.startswith(expected_prefix):
                errors.append(
                    f"onboarding_profiles.json ({ent_id}): ref_template requires prefix "
                    f"{expected_prefix!r}"
                )
        return errors
    return []


def _load_catalog_entry_ids(
    base_dir: Path,
    registry: Mapping[str, Mapping[str, Any]],
    catalog_file: str,
) -> set[str]:
    """Return the set of unique entry IDs present in a registered catalog file."""
    reg = registry.get(catalog_file)
    if not isinstance(reg, Mapping):
        return set()
    coll_key = reg.get("collection_key")
    id_field = reg.get("entry_id_field")
    if not isinstance(coll_key, str) or not isinstance(id_field, str):
        return set()
    data, err = _read_json_dict(base_dir / "catalogs" / catalog_file)
    if err is not None or data is None:
        return set()
    entries = data.get(coll_key, [])
    if not isinstance(entries, list):
        return set()
    return {
        str(item[id_field]).strip()
        for item in entries
        if isinstance(item, Mapping)
        and isinstance(item.get(id_field), str)
        and item[id_field].strip()
    }


def _schema_item_properties(base_dir: Path, schema_rel: str, coll_key: str) -> set[str]:
    """Return top-level property keys declared on ``properties[coll_key].items``."""
    schema_data, schema_err = _read_json_dict(base_dir / schema_rel)
    if schema_err is not None or schema_data is None:
        return set()
    coll_schema = schema_data.get("properties", {}).get(coll_key, {})
    items = coll_schema.get("items", {}) if isinstance(coll_schema, Mapping) else {}
    props = items.get("properties", {}) if isinstance(items, Mapping) else {}
    return set(props) if isinstance(props, Mapping) else set()


def _check_catalog_disallowed_fields(
    catalog_file: str,
    reg_entry: Mapping[str, Any],
    disallowed_fields: set[str],
    base_dir: Path,
) -> list[str]:
    """Check one catalog file and its Draft 2020-12 schema for disallowed inline fields."""
    coll_key = reg_entry.get("collection_key")
    if not disallowed_fields or not isinstance(coll_key, str):
        return []
    errors: list[str] = []
    schema_rel = str(reg_entry.get("schema_path", "")).strip()
    if schema_rel:
        bad_schema_keys = sorted(
            disallowed_fields & _schema_item_properties(base_dir, schema_rel, coll_key)
        )
        if bad_schema_keys:
            errors.append(f"{schema_rel}: disallowed inline schema properties {bad_schema_keys}")
    data, read_err = _read_json_dict(base_dir / "catalogs" / catalog_file)
    if read_err is not None or data is None:
        return errors
    id_field = str(reg_entry.get("entry_id_field") or "id")
    for idx, entry in enumerate(data.get(coll_key, [])):
        if isinstance(entry, Mapping):
            bad_entry_keys = sorted(disallowed_fields & set(entry))
            if bad_entry_keys:
                eid = str(entry.get(id_field) or f"index_{idx}")
                errors.append(f"{catalog_file} ({eid}): disallowed inline fields {bad_entry_keys}")
    return errors


def _check_direct_companion_fk(
    rule: Mapping[str, Any],
    entries: Sequence[Mapping[str, Any]],
    base_dir: Path,
    registry: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Verify foreign-key membership and optional complete coverage for a 1:1 companion catalog."""
    comp_cat = str(rule["companion_catalog"])
    fk_field = str(rule["foreign_key_field"])
    parent_cat = str(rule["parent_catalog"])
    parent_ids = _load_catalog_entry_ids(base_dir, registry, parent_cat)
    seen: set[str] = set()
    errors: list[str] = []
    for entry in entries:
        fk = str(entry.get(fk_field, "")).strip()
        if not fk:
            errors.append(f"{comp_cat}: missing foreign key {fk_field!r}")
            continue
        if fk in seen:
            errors.append(f"{comp_cat}: duplicate foreign key {fk!r}")
        seen.add(fk)
        if fk not in parent_ids:
            errors.append(f"{comp_cat}: orphan {fk_field} {fk!r} absent from {parent_cat}")
    if rule.get("require_complete_coverage") is True:
        missing = sorted(parent_ids - seen)
        for mid in missing:
            errors.append(f"{comp_cat}: missing companion record for {parent_cat} entry {mid!r}")
    return errors


def _check_multi_catalog_entry(  # noqa: PLR0913
    entry: Mapping[str, Any],
    *,
    comp_cat: str,
    cat_field: str,
    fk_field: str,
    seen_pairs: set[tuple[str, str]],
    ids_cache: dict[str, set[str]],
    base_dir: Path,
    registry: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Validate foreign-key membership and secret template prefix for one centralized profile."""
    target_cat = str(entry.get(cat_field, "")).strip()
    fk = str(entry.get(fk_field, "")).strip()
    if target_cat not in registry:
        return [f"{comp_cat}: unregistered {cat_field} {target_cat!r}"]
    ids_cache.setdefault(target_cat, _load_catalog_entry_ids(base_dir, registry, target_cat))
    errors: list[str] = []
    pair = (target_cat, fk)
    if pair in seen_pairs:
        errors.append(f"{comp_cat}: duplicate profile for ({target_cat}, {fk!r})")
    seen_pairs.add(pair)
    if fk not in ids_cache[target_cat]:
        errors.append(f"{comp_cat}: orphan {fk_field} {fk!r} absent from {target_cat}")
    if entry.get("entity_kind") == "secret_adapter":
        tpl = str(entry.get("ref_template", "")).strip()
        if not tpl.startswith(f"secret://{fk}/"):
            errors.append(f"{comp_cat} ({fk}): ref_template requires prefix 'secret://{fk}/'")
    return errors


def _check_multi_catalog_companion_fk(
    rule: Mapping[str, Any],
    entries: Sequence[Mapping[str, Any]],
    base_dir: Path,
    registry: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Verify foreign-key integrity and coverage for a centralized multi-catalog companion."""
    comp_cat = str(rule["companion_catalog"])
    cat_field = str(rule["entity_catalog_field"])
    fk_field = str(rule["foreign_key_field"])
    seen_pairs: set[tuple[str, str]] = set()
    ids_cache: dict[str, set[str]] = {}
    errors: list[str] = []
    for entry in entries:
        errors.extend(
            _check_multi_catalog_entry(
                entry,
                comp_cat=comp_cat,
                cat_field=cat_field,
                fk_field=fk_field,
                seen_pairs=seen_pairs,
                ids_cache=ids_cache,
                base_dir=base_dir,
                registry=registry,
            )
        )
    for req_cat in rule.get("require_complete_coverage_for_catalogs", []):
        cleaned = str(req_cat).strip()
        ids_cache.setdefault(cleaned, _load_catalog_entry_ids(base_dir, registry, cleaned))
        covered = {eid for cat, eid in seen_pairs if cat == cleaned}
        for missing_id in sorted(ids_cache[cleaned] - covered):
            errors.append(
                f"{comp_cat}: missing onboarding profile for {cleaned} entry {missing_id!r}"
            )
    return errors


def _check_companion_foreign_key_rule(
    rule: Mapping[str, Any],
    base_dir: Path,
    registry: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Validate one declarative companion_foreign_keys rule from normalization_policy."""
    comp_cat = str(rule.get("companion_catalog", "")).strip()
    coll_key = str(rule.get("companion_collection_key", "")).strip()
    data, read_err = _read_json_dict(base_dir / "catalogs" / comp_cat)
    if read_err is not None or data is None:
        return [read_err or f"missing companion catalog: {comp_cat}"]
    raw_entries = data.get(coll_key)
    if not isinstance(raw_entries, list):
        return [f"{comp_cat}: missing or invalid {coll_key!r} array"]
    entries = [item for item in raw_entries if isinstance(item, Mapping)]
    if isinstance(rule.get("entity_catalog_field"), str) and rule["entity_catalog_field"].strip():
        return _check_multi_catalog_companion_fk(rule, entries, base_dir, registry)
    if isinstance(rule.get("parent_catalog"), str) and rule["parent_catalog"].strip():
        return _check_direct_companion_fk(rule, entries, base_dir, registry)
    return [
        f"{comp_cat}: companion_foreign_keys rule requires parent_catalog or entity_catalog_field"
    ]


def _check_onboarding_preset_templates(
    base_dir: Path,
    disallowed_by_catalog: Mapping[str, set[str]],
    disallowed_onboarding_fields: set[str],
    centralized_catalogs: set[str],
) -> list[str]:
    """Verify onboarding preset payload_template objects omit disallowed inline fields."""
    presets_data, err = _read_json_dict(base_dir / "catalogs" / "onboarding_presets.json")
    if err is not None or presets_data is None:
        return []
    errors: list[str] = []
    for preset in presets_data.get("presets", []):
        if not isinstance(preset, Mapping):
            continue
        pid = str(preset.get("preset_id", "")).strip() or "<missing_preset_id>"
        target_cat = str(preset.get("target_catalog", "")).strip()
        template = preset.get("payload_template")
        if not isinstance(template, Mapping) or target_cat in centralized_catalogs:
            continue
        disallowed = set(disallowed_by_catalog.get(target_cat, set()))
        if target_cat != "secrets.json" or preset.get("entry_kind") != "secret_ref":
            disallowed |= disallowed_onboarding_fields
        bad_keys = sorted(disallowed & set(template))
        if bad_keys:
            errors.append(
                f"onboarding_presets.json ({pid}): payload_template for {target_cat} contains "
                f"disallowed inline fields {bad_keys}"
            )
    return errors


def _load_default_normalization_policy(base_dir: Path) -> Mapping[str, Any]:
    """Load normalization_policy from catalogs/gates.json when callers omit an override."""
    gates_data, err = _read_json_dict(base_dir / GATES_CATALOG_PATH)
    if err is not None or gates_data is None:
        return {}
    for gate in gates_data.get("gates", []):
        if isinstance(gate, Mapping) and gate.get("check_id") == "catalog_normalization_gate":
            pol = gate.get("normalization_policy")
            if isinstance(pol, Mapping):
                return pol
    return {}


def _parse_normalization_policy(
    policy: Mapping[str, Any],
) -> tuple[set[str], set[str], dict[str, set[str]]]:
    """Normalize centralized catalogs and disallowed inline field sets from policy."""
    centralized = {
        str(item).strip()
        for item in policy.get("centralized_onboarding_catalogs", [])
        if str(item).strip()
    }
    disallowed_onboarding = {
        str(item).strip()
        for item in policy.get("disallowed_entity_onboarding_fields", [])
        if str(item).strip()
    }
    raw_by_cat = policy.get("disallowed_inline_fields_by_catalog", {})
    disallowed_by_cat: dict[str, set[str]] = {}
    if isinstance(raw_by_cat, Mapping):
        for cat, fields in raw_by_cat.items():
            if isinstance(fields, list):
                disallowed_by_cat[str(cat).strip()] = {
                    str(field).strip() for field in fields if str(field).strip()
                }
    return centralized, disallowed_onboarding, disallowed_by_cat


def validate_catalog_normalization(
    base_dir: Path = Path("."),
    *,
    normalization_policy: Mapping[str, Any] | None = None,
) -> list[str]:
    """Enforce catalog normalization, centralized onboarding separation, and foreign-key parity."""
    policy = (
        normalization_policy
        if isinstance(normalization_policy, Mapping)
        else _load_default_normalization_policy(base_dir)
    )
    if not policy:
        return ["catalog_normalization_gate: missing normalization_policy configuration"]
    registry, _protected, errors = load_catalog_registry(base_dir / META_CATALOG_PATH)
    if errors:
        return errors

    centralized, disallowed_onboarding, disallowed_by_cat = _parse_normalization_policy(policy)
    for catalog_file, reg_entry in sorted(registry.items()):
        fields_to_check = set(disallowed_by_cat.get(catalog_file, set()))
        if catalog_file not in centralized:
            fields_to_check |= disallowed_onboarding
        errors.extend(
            _check_catalog_disallowed_fields(catalog_file, reg_entry, fields_to_check, base_dir)
        )

    for rule in policy.get("companion_foreign_keys", []):
        if isinstance(rule, Mapping):
            errors.extend(_check_companion_foreign_key_rule(rule, base_dir, registry))

    if policy.get("validate_preset_templates", True):
        errors.extend(
            _check_onboarding_preset_templates(
                base_dir, disallowed_by_cat, disallowed_onboarding, centralized
            )
        )
    return errors


def validate_roadmap_archiving(  # noqa: PLR0913
    base_dir: Path = Path("."),
    *,
    archive_policy: Mapping[str, Any] | None = None,
    roadmap_path: Path | None = None,
    completed_roadmap_path: Path | None = None,
    roadmap_schema_path: Path | None = None,
    completed_schema_path: Path | None = None,
    required_completed_entries: Sequence[Mapping[str, Any]] | None = None,
) -> list[str]:
    """Enforce active-vs-completed roadmap separation, schema validity, and slice provenance."""
    cfg = _resolve_archive_policy(
        base_dir,
        archive_policy=archive_policy,
        roadmap_path=roadmap_path,
        completed_roadmap_path=completed_roadmap_path,
        roadmap_schema_path=roadmap_schema_path,
        completed_schema_path=completed_schema_path,
        required_completed_entries=required_completed_entries,
    )
    active_entries, errors = _load_and_validate_archive_store(
        cfg["active_path"], cfg["active_schema"], cfg["active_key"], "roadmap.json"
    )
    completed_entries, comp_errors = _load_and_validate_archive_store(
        cfg["completed_path"],
        cfg["completed_schema"],
        cfg["completed_key"],
        "roadmap_completed.json",
    )
    errors.extend(comp_errors)

    active_by_id, active_entry_errors = _index_and_check_archive_entries(
        active_entries,
        id_field=cfg["id_field"],
        completed_status=cfg["completed_status"],
        expect_completed=False,
        label="roadmap.json",
    )
    completed_by_id, comp_entry_errors = _index_and_check_archive_entries(
        completed_entries,
        id_field=cfg["id_field"],
        completed_status=cfg["completed_status"],
        expect_completed=True,
        label="roadmap_completed.json",
    )
    errors.extend(active_entry_errors)
    errors.extend(comp_entry_errors)

    duplicates = sorted(set(active_by_id) & set(completed_by_id))
    for dup_id in duplicates:
        errors.append(
            f"roadmap_archiving: duplicate {cfg['id_field']} {dup_id!r} present in both "
            "roadmap.json and roadmap_completed.json"
        )

    errors.extend(_check_cross_store_dependencies(active_by_id, completed_by_id))
    errors.extend(
        _check_required_completed_provenance(
            completed_by_id,
            cfg["required_completed"],
            completed_status=cfg["completed_status"],
        )
    )
    active_raw, _ = _read_json_dict(cfg["active_path"])
    if isinstance(active_raw, Mapping) and "prioritization_policy" in active_raw:
        raw_policy = active_raw.get("prioritization_policy")
        if isinstance(raw_policy, Mapping):
            errors.extend(validate_roadmap_prioritization_policy(raw_policy, active_entries))
    return errors
