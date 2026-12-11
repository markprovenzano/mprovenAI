"""Catalog and entry onboarding record validation."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks import (
    CATALOG_ENTRY_ONBOARDING_SCHEMA_PATH,
    CATALOG_ONBOARDING_SCHEMA_PATH,
    META_CATALOG_PATH,
)
from mprovenAI.harness.catalog_hygiene_checks.candidate_checks import (
    _check_candidate_gate_tool_ref,
    _check_candidate_model_entry,
    _check_candidate_onboarding_preset_entry,
    _check_candidate_required_and_unique,
    _check_candidate_secret_adapter_entry,
    _check_candidate_skill_entry,
    _check_candidate_tool_entry,
    _validate_secret_setup_metadata,
)
from mprovenAI.harness.catalog_hygiene_checks.loaders import (
    _check_text_hygiene,
    _read_json_dict,
    _validate_strict_schema_file,
    load_catalog_registry,
)
from mprovenAI.harness.catalog_hygiene_checks.normalization import _check_candidate_companion_entry
from mprovenAI.harness.catalog_hygiene_checks.roadmap import _check_candidate_roadmap_entry
from mprovenAI.harness.catalog_hygiene_checks.topology import _check_candidate_topology_parity
from mprovenAI.harness.validate import load_schema, validate_payload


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
