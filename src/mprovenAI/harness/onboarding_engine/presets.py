"""Guided onboarding preset loading, listing, and cross-catalog validation."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import load_catalog_registry
from mprovenAI.harness.onboarding_engine.support import (
    ONBOARDING_PRESETS_CATALOG_PATH,
    ONBOARDING_PRESETS_SCHEMA_PATH,
    _check_serialized_hygiene,
    _load_secrets_adapters,
    _read_json_object,
)
from mprovenAI.harness.skill_engine.catalog import SKILLS_CATALOG_PATH
from mprovenAI.harness.skill_engine.policy import load_check_selection_policy
from mprovenAI.harness.validate import load_schema, validate_payload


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
