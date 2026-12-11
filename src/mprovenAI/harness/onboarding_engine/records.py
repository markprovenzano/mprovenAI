"""Candidate onboarding records, companion drafts, and preset rendering."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.onboarding_engine.inputs import (
    _collect_validated_inputs,
    _scan_user_inputs_for_sensitive_values,
)
from mprovenAI.harness.onboarding_engine.presets import get_onboarding_preset
from mprovenAI.harness.onboarding_engine.secrets import _build_secret_setup_from_inputs
from mprovenAI.harness.onboarding_engine.support import (
    MODEL_CAPABILITIES_SCHEMA_PATH,
    ONBOARDING_PRESETS_CATALOG_PATH,
    ONBOARDING_PROFILES_SCHEMA_PATH,
    SECRET_HELPER_FIELDS,
    _check_serialized_hygiene,
)
from mprovenAI.harness.validate import load_schema, validate_payload


def _apply_optional_overrides(
    payload: dict[str, Any],
    user_inputs: Mapping[str, Any],
) -> None:
    """Merge safe optional non-secret overrides onto the core entity payload."""
    for optional_key in (
        "mcp_server",
        "applies_to_harnesses",
        "required_tools",
        "delegation_tier",
        "fallback_chain",
        "upstream_model",
        "capabilities",
        "user_agent",
        "default_headers",
    ):
        if optional_key in user_inputs and (
            optional_key in payload or optional_key in {"user_agent", "default_headers"}
        ):
            payload[optional_key] = copy.deepcopy(user_inputs[optional_key])


def _build_companion_drafts(
    preset: Mapping[str, Any],
    entry_id: str,
    user_inputs: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Build normalized companion records for model_capabilities and onboarding_profiles."""
    if str(preset.get("entry_kind", "")) != "model" or not entry_id:
        return []
    companions: list[dict[str, Any]] = []
    raw_labels = user_inputs.get("capability_labels")
    if isinstance(raw_labels, Mapping):
        companions.append(
            {
                "target_catalog": "model_capabilities.json",
                "entry_id": entry_id,
                "entry_payload": {
                    "model_id": entry_id,
                    **copy.deepcopy(dict(raw_labels)),
                    "schema_maturity": str(raw_labels.get("schema_maturity", "provisional")),
                },
            }
        )
    raw_profile = user_inputs.get("onboarding_profile")
    if isinstance(raw_profile, Mapping):
        companions.append(
            {
                "target_catalog": "onboarding_profiles.json",
                "entry_id": f"models:{entry_id}",
                "entry_payload": {
                    "profile_id": f"models:{entry_id}",
                    "entity_catalog": "models.json",
                    "entity_id": entry_id,
                    "entity_kind": "model",
                    **copy.deepcopy(dict(raw_profile)),
                    "schema_maturity": str(raw_profile.get("schema_maturity", "provisional")),
                    "status": str(raw_profile.get("status", "active")),
                },
            }
        )
    return companions


def _validate_companion_drafts(
    companions: Sequence[Mapping[str, Any]],
    *,
    base_dir: Path,
) -> list[str]:
    """Validate optional companion capability and onboarding profile drafts against schemas."""
    errors: list[str] = []
    schema_specs = {
        "model_capabilities.json": (MODEL_CAPABILITIES_SCHEMA_PATH, "model_capabilities"),
        "onboarding_profiles.json": (ONBOARDING_PROFILES_SCHEMA_PATH, "profiles"),
    }
    for comp in companions:
        target_cat = str(comp.get("target_catalog", "")).strip()
        spec = schema_specs.get(target_cat)
        if spec is None:
            continue
        schema_rel, collection_key = spec
        schema_path = base_dir / schema_rel
        payload = comp.get("entry_payload")
        if not schema_path.is_file() or not isinstance(payload, Mapping):
            continue
        errs = validate_payload({collection_key: [dict(payload)]}, load_schema(schema_path))
        errors.extend(f"companion {target_cat}: {err}" for err in errs)
        errors.extend(_check_serialized_hygiene(f"companion {target_cat}", payload))
    return errors


def _assemble_candidate_record(  # noqa: PLR0913
    preset: Mapping[str, Any],
    resolved_inputs: Mapping[str, Any],
    user_inputs: Mapping[str, Any],
    *,
    effective_status: str,
    secret_ref: str | None,
    secret_setup: Mapping[str, Any] | None,
    submitted_by: str,
    source: str,
) -> tuple[str, dict[str, Any]]:
    """Build a schema-valid ``catalog_entry_onboarding`` record from merged preset inputs."""
    payload = copy.deepcopy(preset["payload_template"])
    for key, val in resolved_inputs.items():
        if key not in SECRET_HELPER_FIELDS:
            payload[key] = val
    _apply_optional_overrides(payload, user_inputs)
    payload["status"] = effective_status
    if secret_ref is not None:
        payload["secret_ref"] = secret_ref

    id_field_map = {"model": "model_id", "skill": "skill_id", "tool": "tool_id"}
    entry_kind = str(preset["entry_kind"])
    entry_id = str(payload.get(id_field_map.get(entry_kind, "id"), "")).strip()
    record: dict[str, Any] = {
        "target_catalog": str(preset["target_catalog"]),
        "entry_id": entry_id,
        "target_status": effective_status,
        "entry_kind": entry_kind,
        "entry_payload": payload,
        "provenance": {"submitted_by": submitted_by.strip() or "end_user", "source": source},
        "onboarding_stage": "candidate",
        "schema_maturity": "provisional",
    }
    if isinstance(payload.get("delegation_tier"), str) and payload["delegation_tier"].strip():
        record["delegation_tier"] = payload["delegation_tier"]
    if secret_setup is not None:
        record["secret_setup"] = dict(secret_setup)
    elif entry_kind == "model" and not preset.get("requires_secret_ref"):
        record["secret_setup"] = {
            "secret_ref": None,
            "adapter_id": None,
            "target_environments": ["local"],
            "external_store_confirmed": True,
            "redaction_verified": True,
        }
    return entry_id, record


def render_onboarding_record_from_preset(  # noqa: PLR0913
    preset_id: str,
    user_inputs: Mapping[str, Any],
    *,
    submitted_by: str = "end_user",
    source: str = "guided_setup",
    target_status: str | None = None,
    target_environments: Sequence[str] | None = None,
    base_dir: Path = Path("."),
    presets_path: Path | None = None,
) -> dict[str, Any]:
    """Render a candidate onboarding record or secret plan cleanly from a catalog preset."""
    resolved_presets = presets_path or (base_dir / ONBOARDING_PRESETS_CATALOG_PATH)
    preset = get_onboarding_preset(preset_id, catalog_path=resolved_presets)
    if preset is None:
        return {
            "status": "blocked",
            "preset_id": preset_id,
            "record": None,
            "errors": [f"onboarding preset {preset_id!r} absent from {resolved_presets}"],
            "guidance": "Choose an active preset_id listed in catalogs/onboarding_presets.json.",
        }

    sensitive_errors = _scan_user_inputs_for_sensitive_values(user_inputs)
    if sensitive_errors:
        return {
            "status": "blocked",
            "preset_id": preset_id,
            "record": None,
            "errors": sensitive_errors,
            "guidance": (
                "Raw credentials and PII stay strictly outside Git and onboarding forms. "
                "Store the secret in an external store from catalogs/secrets.json and provide "
                "only the logical adapter, scope, and key label."
            ),
        }

    resolved_inputs, input_errors = _collect_validated_inputs(preset, user_inputs)
    secret_ref, secret_setup, secret_steps, secret_errs = _build_secret_setup_from_inputs(
        preset,
        resolved_inputs,
        target_environments=target_environments,
        base_dir=base_dir,
    )
    all_errors = input_errors + secret_errs
    if all_errors:
        return {
            "status": "blocked",
            "preset_id": preset_id,
            "record": None,
            "errors": all_errors,
            "plain_english_steps": list(preset.get("plain_english_steps", [])),
            "guidance": f"Complete the highlighted onboarding fields: {'; '.join(all_errors)}.",
        }

    effective_status = str(target_status or preset.get("default_target_status", "planned")).strip()
    if preset.get("entry_kind") == "secret_ref":
        return {
            "status": "rendered",
            "preset_id": preset_id,
            "entry_kind": "secret_ref",
            "target_catalog": str(preset["target_catalog"]),
            "verification_profile_id": str(preset["verification_profile_id"]),
            "secret_ref": secret_ref,
            "secret_setup": secret_setup,
            "setup_steps": secret_steps,
            "plain_english_steps": list(preset.get("plain_english_steps", [])),
            "record": None,
            "errors": [],
            "guidance": (
                f"Logical reference {secret_ref} is ready. Store the raw value strictly in "
                "your external secret backend outside Git."
            ),
        }

    entry_id, record = _assemble_candidate_record(
        preset,
        resolved_inputs,
        user_inputs,
        effective_status=effective_status,
        secret_ref=secret_ref,
        secret_setup=secret_setup,
        submitted_by=submitted_by,
        source=source,
    )
    companion_records = _build_companion_drafts(preset, entry_id, user_inputs)
    return {
        "status": "rendered",
        "preset_id": preset_id,
        "entry_kind": str(preset["entry_kind"]),
        "target_catalog": str(preset["target_catalog"]),
        "verification_profile_id": str(preset["verification_profile_id"]),
        "record": record,
        "companion_records": companion_records,
        "setup_steps": secret_steps,
        "plain_english_steps": list(preset.get("plain_english_steps", [])),
        "errors": [],
        "guidance": (
            f"Candidate {preset['entry_kind']} entry {entry_id!r} rendered from preset "
            f"{preset_id!r} ready for deterministic onboarding validation."
        ),
    }
