"""Catalog normalization and companion foreign-key checks."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks import GATES_CATALOG_PATH, META_CATALOG_PATH
from mprovenAI.harness.catalog_hygiene_checks.loaders import (
    _load_catalog_entry_ids,
    _read_json_dict,
    _schema_item_properties,
    load_catalog_registry,
)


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
