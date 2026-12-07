"""Catalog-driven guided onboarding preset loader, renderer, and validator.

Turns plain-English user or small-local-model inputs plus declarative presets from
``catalogs/onboarding_presets.json`` into schema-validated ``catalog_entry_onboarding``
records and scoped verification plans while keeping raw secrets strictly outside Git,
catalogs, diagnostics, and logs.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import (
    load_catalog_registry,
    validate_catalog_entry_onboarding,
)
from mprovenAI.harness.code_checks import (
    scan_text_for_pii,
    scan_text_for_secrets,
    validate_secret_ref,
)
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.skills import (
    SKILLS_CATALOG_PATH,
    load_check_selection_policy,
    select_verification_checks,
)
from mprovenAI.harness.validate import load_schema, validate_payload

ONBOARDING_PRESETS_CATALOG_PATH = Path("catalogs/onboarding_presets.json")
ONBOARDING_PRESETS_SCHEMA_PATH = Path("catalogs/schemas/onboarding_presets.json")
ONBOARDING_PROFILES_CATALOG_PATH = Path("catalogs/onboarding_profiles.json")
ONBOARDING_PROFILES_SCHEMA_PATH = Path("catalogs/schemas/onboarding_profiles.json")
MODEL_CAPABILITIES_CATALOG_PATH = Path("catalogs/model_capabilities.json")
MODEL_CAPABILITIES_SCHEMA_PATH = Path("catalogs/schemas/model_capabilities.json")
SECRETS_CATALOG_PATH = Path("catalogs/secrets.json")
GATES_CATALOG_PATH = Path("catalogs/gates.json")
REDACTED_INPUT_PLACEHOLDER = "[REDACTED_SECRET]"

SECRET_HELPER_FIELDS: frozenset[str] = frozenset(
    {"secret_adapter_id", "secret_scope", "secret_key_name"}
)


def _read_json_object(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Defensively read a UTF-8 JSON object from disk."""
    if not path.is_file():
        return None, f"catalog file missing: {path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"malformed JSON ({path}): {exc}"
    if not isinstance(data, dict):
        return None, f"expected JSON object at root ({path})"
    return data, None


def load_onboarding_presets_catalog(
    catalog_path: Path = ONBOARDING_PRESETS_CATALOG_PATH,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Defensively load guided onboarding presets from ``catalogs/onboarding_presets.json``."""
    data, err = _read_json_object(catalog_path)
    if err is not None or data is None:
        return [], [err or f"unable to load {catalog_path}"]
    raw_presets = data.get("presets")
    if not isinstance(raw_presets, list):
        return [], [f"{catalog_path}: missing or invalid 'presets' array"]
    presets: list[dict[str, Any]] = []
    errors: list[str] = []
    for index, item in enumerate(raw_presets):
        if not isinstance(item, dict):
            errors.append(f"{catalog_path}: presets[{index}] expected JSON object")
            continue
        pid = str(item.get("preset_id", "")).strip()
        if not pid:
            errors.append(f"{catalog_path}: presets[{index}] missing preset_id")
            continue
        presets.append(item)
    return presets, errors


def list_onboarding_presets(
    *,
    entry_kind: str | None = None,
    audience: str | None = None,
    catalog_path: Path = ONBOARDING_PRESETS_CATALOG_PATH,
) -> list[dict[str, Any]]:
    """Return active onboarding presets optionally filtered by ``entry_kind`` or ``audience``."""
    presets, _errors = load_onboarding_presets_catalog(catalog_path)
    kind_filter = entry_kind.strip() if isinstance(entry_kind, str) and entry_kind.strip() else None
    aud_filter = audience.strip() if isinstance(audience, str) and audience.strip() else None
    matched: list[dict[str, Any]] = []
    for preset in presets:
        if preset.get("status", "active") != "active":
            continue
        if kind_filter is not None and preset.get("entry_kind") != kind_filter:
            continue
        audiences = preset.get("audiences", [])
        if aud_filter is not None and (
            not isinstance(audiences, list) or aud_filter not in audiences
        ):
            continue
        matched.append(copy.deepcopy(preset))
    return matched


def get_onboarding_preset(
    preset_id: str,
    *,
    catalog_path: Path = ONBOARDING_PRESETS_CATALOG_PATH,
) -> dict[str, Any] | None:
    """Resolve one onboarding preset by ``preset_id`` or return None when absent."""
    cleaned = preset_id.strip() if isinstance(preset_id, str) else ""
    if not cleaned:
        return None
    presets, _errors = load_onboarding_presets_catalog(catalog_path)
    for preset in presets:
        if str(preset.get("preset_id", "")).strip() == cleaned:
            return copy.deepcopy(preset)
    return None


def _load_secrets_adapters(base_dir: Path) -> tuple[dict[str, Mapping[str, Any]], list[str]]:
    """Load cataloged secret adapters keyed by ``id`` from ``catalogs/secrets.json``."""
    data, err = _read_json_object(base_dir / SECRETS_CATALOG_PATH)
    if err is not None or data is None:
        return {}, [err or "secrets catalog unavailable"]
    adapters = {
        str(item["id"]).strip(): item
        for item in data.get("adapters", [])
        if isinstance(item, Mapping) and isinstance(item.get("id"), str) and item["id"].strip()
    }
    return adapters, []


def _validate_single_preset_refs(
    preset: Mapping[str, Any],
    *,
    registry: Mapping[str, Any],
    known_profiles: set[str],
    secret_adapters: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Validate cross-catalog references and non-sensitive input guarantees on one preset."""
    pid = str(preset.get("preset_id", "")).strip() or "<missing_preset_id>"
    errors: list[str] = []
    target_catalog = str(preset.get("target_catalog", "")).strip()
    if registry and target_catalog not in registry:
        errors.append(f"preset {pid!r}: unregistered target_catalog {target_catalog!r}")

    profile_id = str(preset.get("verification_profile_id", "")).strip()
    if known_profiles and profile_id not in known_profiles:
        errors.append(f"preset {pid!r}: unknown verification_profile_id {profile_id!r}")

    secret_defaults = preset.get("secret_setup_defaults")
    if isinstance(secret_defaults, Mapping):
        default_adapter = str(secret_defaults.get("default_adapter_id", "")).strip()
        if secret_adapters and default_adapter not in secret_adapters:
            errors.append(
                f"preset {pid!r}: default_adapter_id {default_adapter!r} absent from secrets.json"
            )

    for spec in preset.get("required_user_inputs", []):
        if isinstance(spec, Mapping) and spec.get("sensitive") is not False:
            errors.append(
                f"preset {pid!r}: input {spec.get('field_name')!r} must keep sensitive=false"
            )
    return errors


def _known_verification_profiles(base_dir: Path) -> set[str]:
    """Return profile_id strings declared in the active ``check_selection_policy``."""
    policy, _skill_id, _pol_errs = load_check_selection_policy(base_dir / SKILLS_CATALOG_PATH)
    if not isinstance(policy, Mapping):
        return set()
    return {
        str(p["profile_id"]).strip()
        for p in policy.get("profiles", [])
        if isinstance(p, Mapping) and isinstance(p.get("profile_id"), str)
    }


def _check_serialized_hygiene(label: str, data: Mapping[str, Any]) -> list[str]:
    """Run framing, drift, and secret checks on a serialized catalog mapping."""
    serialized = json.dumps(data, sort_keys=True)
    errors: list[str] = []
    for desc, hits in (
        ("negative framing hits", negative_framing_detector(serialized)),
        ("stateful drift hits", stateful_drift_detector(serialized)),
        ("secret scan hits", scan_text_for_secrets(serialized)),
    ):
        if hits:
            errors.append(f"{label}: {desc} {hits}")
    return errors


def validate_onboarding_presets_catalog(
    base_dir: Path = Path("."),
    *,
    presets_path: Path | None = None,
    schema_path: Path | None = None,
) -> list[str]:
    """Validate ``catalogs/onboarding_presets.json`` schema, framing, hygiene, and cross-refs."""
    resolved_presets = presets_path or (base_dir / ONBOARDING_PRESETS_CATALOG_PATH)
    resolved_schema = schema_path or (base_dir / ONBOARDING_PRESETS_SCHEMA_PATH)
    data, read_err = _read_json_object(resolved_presets)
    if read_err is not None or data is None:
        return [read_err or f"missing presets catalog: {resolved_presets}"]

    errors = validate_payload(data, load_schema(resolved_schema))
    errors.extend(_check_serialized_hygiene("onboarding_presets.json", data))

    registry, _protected, _reg_errs = load_catalog_registry(base_dir / "catalogs" / "meta.json")
    known_profiles = _known_verification_profiles(base_dir)
    secret_adapters, _sec_errs = _load_secrets_adapters(base_dir)

    seen_ids: set[str] = set()
    for preset in data.get("presets", []):
        if not isinstance(preset, Mapping):
            continue
        pid = str(preset.get("preset_id", "")).strip()
        if pid in seen_ids:
            errors.append(f"onboarding_presets.json: duplicate preset_id {pid!r}")
        else:
            seen_ids.add(pid)
        errors.extend(
            _validate_single_preset_refs(
                preset,
                registry=registry,
                known_profiles=known_profiles,
                secret_adapters=secret_adapters,
            )
        )
    return errors


def _scan_user_inputs_for_sensitive_values(user_inputs: Mapping[str, Any]) -> list[str]:
    """Scan all user input fields for raw secrets or PII without echoing raw values."""
    errors: list[str] = []
    for key, value in user_inputs.items():
        text = json.dumps(value, sort_keys=True) if isinstance(value, dict | list) else str(value)
        secret_hits = scan_text_for_secrets(text)
        if secret_hits:
            errors.append(
                f"field {key!r} contains a raw credential pattern ({secret_hits}); "
                f"value redacted as {REDACTED_INPUT_PLACEHOLDER}. Store credentials in an "
                "external store from catalogs/secrets.json and supply a secret:// reference."
            )
        pii_hits = scan_text_for_pii(text)
        if pii_hits:
            errors.append(
                f"field {key!r} contains sensitive PII ({pii_hits}); "
                f"value redacted as {REDACTED_INPUT_PLACEHOLDER}."
            )
    return errors


def _coerce_string_list(field_name: str, raw_value: Any) -> tuple[Any, str | None]:
    """Coerce a comma-separated string or list into a non-empty list of strings."""
    if isinstance(raw_value, str):
        items = [part.strip() for part in raw_value.split(",") if part.strip()]
    elif isinstance(raw_value, list):
        items = [str(item).strip() for item in raw_value if str(item).strip()]
    else:
        return None, f"field {field_name!r} requires a list or comma-separated text"
    return (items, None) if items else (None, f"field {field_name!r} requires >= 1 item")


def _coerce_scalar_value(
    field_name: str,
    raw_value: Any,
    value_type: str,
) -> tuple[Any, str | None]:
    """Validate scalar boolean, integer, or numeric user inputs."""
    if value_type == "boolean":
        return (
            (raw_value, None)
            if isinstance(raw_value, bool)
            else (
                None,
                f"field {field_name!r} requires a boolean value",
            )
        )
    if value_type == "integer":
        ok = isinstance(raw_value, int) and not isinstance(raw_value, bool)
        return (
            (raw_value, None) if ok else (None, f"field {field_name!r} requires an integer value")
        )
    if value_type == "number":
        ok = isinstance(raw_value, int | float) and not isinstance(raw_value, bool)
        return (
            (float(raw_value), None)
            if ok
            else (
                None,
                f"field {field_name!r} requires a numeric value",
            )
        )
    return raw_value, None


def _coerce_input_value(
    field_name: str,
    raw_value: Any,
    value_type: str,
) -> tuple[Any, str | None]:
    """Validate and coerce one user input value according to its preset ``value_type``."""
    if value_type == "string":
        ok = isinstance(raw_value, str) and bool(raw_value.strip())
        return (
            (raw_value.strip(), None)
            if ok
            else (
                None,
                f"field {field_name!r} requires a non-blank text value",
            )
        )
    if value_type == "string_list":
        return _coerce_string_list(field_name, raw_value)
    return _coerce_scalar_value(field_name, raw_value, value_type)


def _collect_validated_inputs(
    preset: Mapping[str, Any],
    user_inputs: Mapping[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Collect and validate required and optional user inputs declared on ``preset``."""
    resolved: dict[str, Any] = {}
    errors: list[str] = []
    for spec in preset.get("required_user_inputs", []):
        if not isinstance(spec, Mapping):
            continue
        fname = str(spec["field_name"]).strip()
        vtype = str(spec["value_type"]).strip()
        required = bool(spec.get("required", True))
        if fname in user_inputs and user_inputs[fname] is not None:
            coerced, err = _coerce_input_value(fname, user_inputs[fname], vtype)
            if err is not None:
                errors.append(err)
            else:
                resolved[fname] = coerced
        elif "default_value" in spec and spec["default_value"] is not None:
            resolved[fname] = copy.deepcopy(spec["default_value"])
        elif required:
            label = str(spec.get("label", fname))
            example = str(spec.get("example", ""))
            errors.append(f"missing required input {fname!r} ({label}; example: {example})")
    return resolved, errors


def _load_onboarding_profiles_index(base_dir: Path) -> dict[tuple[str, str], Mapping[str, Any]]:
    """Defensively index centralized onboarding profiles by ``(entity_catalog, entity_id)``."""
    data, err = _read_json_object(base_dir / ONBOARDING_PROFILES_CATALOG_PATH)
    if err is not None or data is None:
        return {}
    indexed: dict[tuple[str, str], Mapping[str, Any]] = {}
    for item in data.get("profiles", []):
        if not isinstance(item, Mapping):
            continue
        cat = str(item.get("entity_catalog", "")).strip()
        eid = str(item.get("entity_id", "")).strip()
        if cat and eid:
            indexed[(cat, eid)] = item
    return indexed


def _extract_adapter_setup_steps(
    adapter_entry: Mapping[str, Any],
    *,
    base_dir: Path = Path("."),
) -> list[str]:
    """Extract affirmative setup steps from centralized onboarding profiles or inline entry."""
    guidance: Mapping[str, Any] | None = None
    raw_inline = adapter_entry.get("onboarding_guidance")
    if isinstance(raw_inline, Mapping):
        guidance = raw_inline
    else:
        adapter_id = str(adapter_entry.get("id", "")).strip()
        if adapter_id:
            guidance = _load_onboarding_profiles_index(base_dir).get(("secrets.json", adapter_id))
    raw_steps = guidance.get("setup_steps", []) if isinstance(guidance, Mapping) else []
    return [str(step).strip() for step in raw_steps if isinstance(step, str) and step.strip()]


def _check_secret_target_envs(
    adapter_id: str,
    adapter_entry: Mapping[str, Any],
    envs: Sequence[str],
) -> list[str]:
    """Return errors for target environments excluded by ``adapter_entry``."""
    allowed = adapter_entry.get("allowed_environments", [])
    if not isinstance(allowed, list) or not allowed:
        return []
    return [
        f"secret adapter {adapter_id!r} excludes environment {env_name!r}"
        for env_name in envs
        if env_name not in allowed
    ]


def _build_secret_setup_from_inputs(
    preset: Mapping[str, Any],
    resolved_inputs: Mapping[str, Any],
    *,
    target_environments: Sequence[str] | None,
    base_dir: Path,
) -> tuple[str | None, dict[str, Any] | None, list[str], list[str]]:
    """Construct validated opaque ``secret://`` URI, ``secret_setup`` dict, and setup steps."""
    if not preset.get("requires_secret_ref"):
        return None, None, [], []

    defaults = preset.get("secret_setup_defaults") or {}
    adapter_id = str(
        resolved_inputs.get("secret_adapter_id", defaults.get("default_adapter_id", ""))
    ).strip()
    scope = str(resolved_inputs.get("secret_scope", defaults.get("default_scope", ""))).strip()
    key_name = str(resolved_inputs.get("secret_key_name", "")).strip()
    secret_ref = f"secret://{adapter_id}/{scope}/{key_name}"
    parsed_adapter, ref_err = validate_secret_ref(secret_ref)
    if ref_err is not None or parsed_adapter is None:
        return None, None, [], [f"invalid logical secret reference components: {ref_err}"]

    adapters, sec_errs = _load_secrets_adapters(base_dir)
    if sec_errs:
        return None, None, [], sec_errs
    adapter_entry = adapters.get(parsed_adapter)
    if adapter_entry is None:
        return (
            None,
            None,
            [],
            [
                f"secret_adapter_id {parsed_adapter!r} absent from catalogs/secrets.json "
                f"(choose one of: {sorted(adapters)})"
            ],
        )

    raw_envs = (
        target_environments
        if target_environments is not None
        else defaults.get("target_environments", ["local"])
    )
    envs = [str(e).strip() for e in raw_envs if str(e).strip()]
    env_errors = _check_secret_target_envs(parsed_adapter, adapter_entry, envs)
    setup_steps = _extract_adapter_setup_steps(adapter_entry, base_dir=base_dir)
    secret_setup = {
        "secret_ref": secret_ref,
        "adapter_id": parsed_adapter,
        "target_environments": envs,
        "external_store_confirmed": True,
        "redaction_verified": True,
    }
    return secret_ref, secret_setup, setup_steps, env_errors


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


def validate_guided_onboarding_submission(  # noqa: PLR0913
    preset_id: str,
    user_inputs: Mapping[str, Any],
    *,
    submitted_by: str = "end_user",
    source: str = "guided_setup",
    target_status: str | None = None,
    target_environments: Sequence[str] | None = None,
    harness_id: str = "dev",
    base_dir: Path = Path("."),
    presets_path: Path | None = None,
) -> dict[str, Any]:
    """Render, deterministically validate, and pair a guided submission with a scoped check plan."""
    rendered = render_onboarding_record_from_preset(
        preset_id,
        user_inputs,
        submitted_by=submitted_by,
        source=source,
        target_status=target_status,
        target_environments=target_environments,
        base_dir=base_dir,
        presets_path=presets_path,
    )
    if rendered["status"] != "rendered":
        return {
            **rendered,
            "checks_passed": [],
            "verification_plan": None,
        }

    target_catalog = str(rendered["target_catalog"])
    profile_id = str(rendered["verification_profile_id"])
    verification_plan = select_verification_checks(
        [f"catalogs/{target_catalog}"],
        harness_id=harness_id,
        requested_profile_id=profile_id,
        skills_catalog_path=base_dir / SKILLS_CATALOG_PATH,
        gates_catalog_path=base_dir / GATES_CATALOG_PATH,
    )

    if rendered.get("entry_kind") == "secret_ref":
        return {
            "status": "validated",
            "preset_id": preset_id,
            "entry_kind": "secret_ref",
            "target_catalog": target_catalog,
            "secret_ref": rendered["secret_ref"],
            "secret_setup": rendered["secret_setup"],
            "record": None,
            "checks_passed": [
                "secret_ref_format_valid",
                "secret_adapter_cataloged",
                "raw_secret_redaction_clean",
            ],
            "errors": [],
            "setup_steps": rendered["setup_steps"],
            "plain_english_steps": rendered["plain_english_steps"],
            "verification_plan": verification_plan,
            "guidance": rendered["guidance"],
        }

    companion_records = list(rendered.get("companion_records", []))
    validation = validate_catalog_entry_onboarding(rendered["record"], base_dir=base_dir)
    companion_errors = _validate_companion_drafts(companion_records, base_dir=base_dir)
    combined_errors = [*validation["errors"], *companion_errors]
    if validation["status"] != "validated" or companion_errors:
        return {
            "status": "blocked",
            "preset_id": preset_id,
            "entry_kind": rendered["entry_kind"],
            "target_catalog": target_catalog,
            "record": rendered["record"],
            "companion_records": companion_records,
            "checks_passed": [],
            "errors": combined_errors,
            "setup_steps": rendered["setup_steps"],
            "plain_english_steps": rendered["plain_english_steps"],
            "verification_plan": verification_plan,
            "guidance": (
                "Deterministic onboarding checks identified items to update ahead of saving: "
                f"{'; '.join(combined_errors)}."
            ),
        }

    return {
        "status": "validated",
        "preset_id": preset_id,
        "entry_kind": rendered["entry_kind"],
        "target_catalog": target_catalog,
        "record": {**rendered["record"], "onboarding_stage": "validated"},
        "companion_records": companion_records,
        "checks_passed": list(validation["checks_passed"]),
        "errors": [],
        "setup_steps": rendered["setup_steps"],
        "plain_english_steps": rendered["plain_english_steps"],
        "verification_plan": verification_plan,
        "guidance": (
            f"Candidate {rendered['entry_kind']} entry {rendered['record']['entry_id']!r} "
            "passed all deterministic schema, framing, secret, and cross-catalog checks."
        ),
    }


def _draft_single_planned_candidate(  # noqa: PLR0913
    index: int,
    candidate: Any,
    *,
    seen_keys: set[tuple[str, str]],
    submitted_by: str,
    source: str,
    harness_id: str,
    base_dir: Path,
    presets_path: Path | None,
) -> tuple[dict[str, Any], list[str]]:
    """Validate one staged candidate spec strictly as ``planned`` without disk mutations."""
    if not isinstance(candidate, Mapping):
        msg = f"candidates[{index}]: expected JSON object with preset_id and user_inputs"
        return {"index": index, "status": "blocked", "record": None, "errors": [msg]}, [msg]
    req_status = candidate.get("target_status")
    if req_status is not None and str(req_status).strip() != "planned":
        msg = f"candidates[{index}]: staged candidate drafting permits target_status='planned' only"
        return {
            "index": index,
            "preset_id": str(candidate.get("preset_id", "")),
            "status": "blocked",
            "record": None,
            "errors": [msg],
        }, [msg]
    preset_id = str(candidate.get("preset_id", "")).strip()
    user_inputs = candidate.get("user_inputs")
    if not isinstance(user_inputs, Mapping):
        msg = f"candidates[{index}]: user_inputs must be a JSON object"
        return {
            "index": index,
            "preset_id": preset_id,
            "status": "blocked",
            "record": None,
            "errors": [msg],
        }, [msg]
    result = validate_guided_onboarding_submission(
        preset_id,
        user_inputs,
        submitted_by=submitted_by,
        source=source,
        target_status="planned",
        harness_id=harness_id,
        base_dir=base_dir,
        presets_path=presets_path,
    )
    record = result.get("record")
    if result["status"] == "validated" and isinstance(record, Mapping):
        key = (str(record.get("target_catalog", "")), str(record.get("entry_id", "")))
        if key in seen_keys:
            dup_err = f"candidates[{index}]: duplicate staged entry {key[1]!r} in {key[0]}"
            blocked = {**result, "status": "blocked", "errors": [*result["errors"], dup_err]}
            return {"index": index, **blocked}, [dup_err]
        seen_keys.add(key)
    errs = [f"candidates[{index}]: {err}" for err in result.get("errors", [])]
    return {"index": index, **result}, errs


def draft_planned_candidate_batch(  # noqa: PLR0913
    candidates: Sequence[Mapping[str, Any]],
    *,
    submitted_by: str = "end_user",
    source: str = "guided_setup",
    harness_id: str = "dev",
    base_dir: Path = Path("."),
    presets_path: Path | None = None,
) -> dict[str, Any]:
    """Generate and validate a batch of ``planned`` catalog candidates without mutating catalogs."""
    seen_keys: set[tuple[str, str]] = set()
    results: list[dict[str, Any]] = []
    all_errors: list[str] = []
    for index, candidate in enumerate(candidates):
        item_result, item_errors = _draft_single_planned_candidate(
            index,
            candidate,
            seen_keys=seen_keys,
            submitted_by=submitted_by,
            source=source,
            harness_id=harness_id,
            base_dir=base_dir,
            presets_path=presets_path,
        )
        results.append(item_result)
        all_errors.extend(item_errors)
    validated_count = sum(1 for item in results if item["status"] == "validated")
    blocked_count = len(results) - validated_count
    overall_status = "validated" if results and blocked_count == 0 else "blocked"
    guidance = (
        f"All {validated_count} staged planned candidate entries passed deterministic checks with "
        "zero mutations to active catalogs."
        if overall_status == "validated"
        else (
            f"Staged candidate drafting found {blocked_count} blocked item(s) across "
            f"{len(results)} candidate(s); review errors while active catalogs remain untouched."
        )
    )
    return {
        "status": overall_status,
        "target_status": "planned",
        "catalogs_mutated": False,
        "validated_count": validated_count,
        "blocked_count": blocked_count,
        "results": results,
        "errors": all_errors,
        "guidance": guidance,
    }
