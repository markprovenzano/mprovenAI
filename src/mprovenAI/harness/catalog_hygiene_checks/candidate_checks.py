"""Per-catalog candidate entry checks used during onboarding."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks.loaders import (
    _load_secret_adapters_map,
    _read_json_dict,
)
from mprovenAI.harness.code_checks import (
    check_model_slot_readiness,
    find_fallback_chain_issues,
    validate_secret_ref,
)
from mprovenAI.harness.skills import load_check_selection_policy, validate_inline_skill_entry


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
