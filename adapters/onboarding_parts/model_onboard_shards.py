"""Provider-aware model shard selection and 3NF catalog batch staging helpers."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.ingest_parts.companion_shards import (
    MODEL_CAPABILITIES_CATALOG,
    ONBOARDING_PROFILES_CATALOG,
    count_shard_entries,
    dump_compact_json,
    exact_post_append_size,
    read_catalog_curation_caps,
    select_capability_shard,
    select_onboarding_profile_shard,
)
from adapters.ingest_parts.companion_synth import (
    synthesize_model_capability_record,
    synthesize_model_onboarding_profile,
)
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.runtime_policy import scan_payload_sensitive_data
from mprovenAI.harness.validate import load_schema, validate_payload

_PROVIDER_SCOPED_SHARDS: dict[str, str] = {"nvidia_nim": "04_nvidia_nim_candidate_slots.json"}
_DEFAULT_MAX_SHARD_LINES = 700
_DEFAULT_MAX_SHARD_ENTRIES = 30
_ENTRY_LINE_RESERVE = 80


def _has_model_shard_headroom(  # noqa: PLR0913
    path: Path,
    *,
    max_lines: int,
    max_entries: int,
    projected_extra_lines: int = 0,
    projected_extra_entries: int = 0,
) -> bool:
    current_lines = len(path.read_text(encoding="utf-8").splitlines()) if path.is_file() else 0
    if (current_lines + projected_extra_lines + _ENTRY_LINE_RESERVE) > max_lines:
        return False
    current_entries = count_shard_entries(path, "models")
    return (current_entries + projected_extra_entries + 1) <= max_entries


def _preferred_model_shards(is_local: bool, provider: str | None) -> tuple[tuple[str, ...], str]:
    prov = (provider or "").strip().lower()
    if is_local:
        return (
            "02_workstation_and_direct_slots.json",
            "01_core_slots.json",
        ), "graduated_local_slots"
    if scoped := _PROVIDER_SCOPED_SHARDS.get(prov):
        return (scoped,), "graduated_cloud_slots"
    return ("03_cloud_provider_slots.json",), "graduated_cloud_slots"


def _candidate_model_shard_fits(  # noqa: PLR0913
    candidate: Path,
    *,
    require_existing: bool,
    caps: tuple[int, int],
    record: Mapping[str, Any] | None = None,
    staged_docs: Mapping[Path, Mapping[str, Any]] | None = None,
    projected_extra_lines: int = 0,
    projected_extra_entries: int = 0,
    projected_lines_by_path: Mapping[Path, int] | None = None,
    projected_entries_by_path: Mapping[Path, int] | None = None,
) -> bool:
    if require_existing and not candidate.is_file():
        return False
    if record is not None:
        lines_after, entries_after = exact_post_append_size(
            candidate, "models", record, staged_docs=staged_docs
        )
        return lines_after <= caps[0] and entries_after <= caps[1]
    extra_l = projected_extra_lines + (
        projected_lines_by_path.get(candidate, 0) if projected_lines_by_path else 0
    )
    extra_e = projected_extra_entries + (
        projected_entries_by_path.get(candidate, 0) if projected_entries_by_path else 0
    )
    if not candidate.is_file() and extra_l == 0 and extra_e == 0:
        return True
    return _has_model_shard_headroom(
        candidate,
        max_lines=caps[0],
        max_entries=caps[1],
        projected_extra_lines=extra_l,
        projected_extra_entries=extra_e,
    )


def select_target_model_shard(  # noqa: PLR0913
    workspace: Path,
    *,
    is_local: bool,
    provider: str | None = None,
    record: Mapping[str, Any] | None = None,
    staged_docs: Mapping[Path, Mapping[str, Any]] | None = None,
    projected_extra_lines: int = 0,
    projected_extra_entries: int = 0,
    projected_lines_by_path: Mapping[Path, int] | None = None,
    projected_entries_by_path: Mapping[Path, int] | None = None,
) -> Path:
    """Choose a provider-appropriate ``catalogs/models/`` shard with line and entry headroom."""
    models_dir = workspace / "catalogs" / "models"
    if not models_dir.is_dir():
        return workspace / "catalogs" / "models.json"
    caps = read_catalog_curation_caps(
        workspace,
        "models.json",
        default_lines=_DEFAULT_MAX_SHARD_LINES,
        default_entries=_DEFAULT_MAX_SHARD_ENTRIES,
    )
    preferred, overflow_suffix = _preferred_model_shards(is_local, provider)

    def _fits(candidate: Path, *, require_existing: bool) -> bool:
        return _candidate_model_shard_fits(
            candidate,
            require_existing=require_existing,
            caps=caps,
            record=record,
            staged_docs=staged_docs,
            projected_extra_lines=projected_extra_lines,
            projected_extra_entries=projected_extra_entries,
            projected_lines_by_path=projected_lines_by_path,
            projected_entries_by_path=projected_entries_by_path,
        )

    for name in preferred:
        candidate = models_dir / name
        if _fits(candidate, require_existing=True):
            return candidate
    for idx in range(5, 99):
        candidate = models_dir / f"{idx:02d}_{overflow_suffix}.json"
        if _fits(candidate, require_existing=False):
            return candidate
    return models_dir / f"98_{overflow_suffix}.json"


def validate_catalog_doc(doc: Mapping[str, Any], schema_path: Path, label: str) -> list[str]:
    """Validate one candidate catalog document against Draft 2020-12 schema and gates."""
    if not schema_path.is_file():
        return [f"{label}: schema missing on disk ({schema_path})"]
    errs = [f"{label}: {e}" for e in validate_payload(dict(doc), load_schema(schema_path))]
    serialized = json.dumps(doc, sort_keys=True)
    if framing := negative_framing_detector(serialized):
        errs.append(f"{label}: negative framing hits {framing}")
    if drift := stateful_drift_detector(serialized):
        errs.append(f"{label}: stateful drift hits {drift}")
    if sensitive := scan_payload_sensitive_data(doc, check_pii=True):
        errs.append(f"{label}: unredacted sensitive data {sorted(set(sensitive))}")
    return errs


def load_json_doc(path: Path, default_key: str) -> dict[str, Any]:
    """Load an existing JSON mapping from disk or initialize an empty collection."""
    if not path.is_file():
        return {default_key: []}
    parsed = json.loads(path.read_text(encoding="utf-8"))
    return dict(parsed) if isinstance(parsed, Mapping) else {default_key: []}


def rel_posix(path: Path, root: Path) -> str:
    """Return a clean POSIX path relative to ``root`` when contained."""
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _schema_for_staged_path(
    path: Path,
    schemas_dir: Path,
    cap_path: Path | None = None,
    prof_path: Path | None = None,
) -> Path:
    """Resolve the Draft 2020-12 schema for a staged single-file or sharded catalog path."""
    if (
        path == cap_path
        or path.name == MODEL_CAPABILITIES_CATALOG
        or path.parent.name == "model_capabilities"
    ):
        return schemas_dir / MODEL_CAPABILITIES_CATALOG
    if (
        path == prof_path
        or path.name == ONBOARDING_PROFILES_CATALOG
        or path.parent.name == "onboarding_profiles"
    ):
        return schemas_dir / ONBOARDING_PROFILES_CATALOG
    return schemas_dir / "models.json"


def validate_staged_docs(
    staged_docs: Mapping[Path, dict[str, Any]],
    schemas_dir: Path,
    cap_path: Path | None = None,
    prof_path: Path | None = None,
) -> list[str]:
    """Validate all staged 3NF catalog files against their respective Draft 2020-12 schemas."""
    errors: list[str] = []
    for path, doc in staged_docs.items():
        schema_p = _schema_for_staged_path(path, schemas_dir, cap_path, prof_path)
        errors.extend(validate_catalog_doc(doc, schema_p, path.name))
    return errors


def _disambiguate_slot_id(base_id: str, seen_ids: set[str]) -> str:
    if base_id not in seen_ids:
        return base_id
    idx = 2
    while f"{base_id}_{idx}" in seen_ids:
        idx += 1
    return f"{base_id}_{idx}"


def _stage_record_to_shard(
    staged_docs: dict[Path, dict[str, Any]],
    shard_counts: tuple[dict[Path, int], dict[Path, int]],
    target_shard: Path,
    collection_key: str,
    record: Mapping[str, Any],
) -> None:
    """Append one record onto a staged shard document and update line and entry counts."""
    shard_added_lines, shard_added_entries = shard_counts
    sdoc = staged_docs.setdefault(target_shard, load_json_doc(target_shard, collection_key))
    sdoc[collection_key] = [*list(sdoc.get(collection_key) or ()), dict(record)]
    shard_added_lines[target_shard] = shard_added_lines.get(target_shard, 0) + len(
        dump_compact_json(dict(record)).splitlines()
    )
    shard_added_entries[target_shard] = shard_added_entries.get(target_shard, 0) + 1


def stage_batch_candidates(
    ws: Path,
    eligible: Sequence[Mapping[str, Any]],
    *,
    existing_models: list[dict[str, Any]],
    secret_backend: str | None,
) -> tuple[list[dict[str, Any]], dict[Path, dict[str, Any]], list[str]]:
    """Synthesize and validate a batch of warehouse-verified slots and 3NF companions."""
    from .model_onboard_synth import ModelOnboardRequest, synthesize_model_entry  # noqa: PLC0415

    schemas_dir = ws / "catalogs" / "schemas"
    staged_docs: dict[Path, dict[str, Any]] = {}
    shard_lines: dict[Path, int] = {}
    shard_entries: dict[Path, int] = {}
    seen_ids = {str(e.get("model_id") or "").strip() for e in existing_models}
    working_models = list(existing_models)
    preview_rows, batch_errors = [], []

    for cand in eligible:
        req = ModelOnboardRequest(
            provider=str(cand["provider"]),
            upstream_model=str(cand["upstream_model"]),
            secret_backend=secret_backend,
            workspace_root=ws,
            eval_priors_override={
                "gate_pass_rate": cand["pass_rate"],
                "sample_count": cand["sample_count"],
                "last_evaluated_at": cand.get("last_evaluated_at"),
            },
        )
        entry, is_local = synthesize_model_entry(req, working_models)
        base_slot_id = str(entry["model_id"])
        slot_id = _disambiguate_slot_id(base_slot_id, seen_ids)
        if slot_id != base_slot_id:
            entry["model_id"] = slot_id
            if isinstance(entry.get("quota_bucket_key"), str) and base_slot_id in str(
                entry["quota_bucket_key"]
            ):
                entry["quota_bucket_key"] = str(entry["quota_bucket_key"]).replace(
                    base_slot_id, slot_id
                )
        cand_errs: list[str] = []
        seen_ids.add(slot_id)
        working_models.append(entry)
        target_shard = select_target_model_shard(
            ws,
            is_local=is_local,
            provider=req.provider,
            record=entry,
            staged_docs=staged_docs,
            projected_lines_by_path=shard_lines,
            projected_entries_by_path=shard_entries,
        )
        _stage_record_to_shard(
            staged_docs, (shard_lines, shard_entries), target_shard, "models", entry
        )
        cap_rec = synthesize_model_capability_record(entry)
        cap_shard = select_capability_shard(
            ws,
            cap_rec,
            staged_docs=staged_docs,
            projected_lines_by_path=shard_lines,
            projected_entries_by_path=shard_entries,
        )
        _stage_record_to_shard(
            staged_docs, (shard_lines, shard_entries), cap_shard, "model_capabilities", cap_rec
        )
        prof_rec = synthesize_model_onboarding_profile(entry)
        prof_shard = select_onboarding_profile_shard(
            ws,
            prof_rec,
            staged_docs=staged_docs,
            projected_lines_by_path=shard_lines,
            projected_entries_by_path=shard_entries,
        )
        _stage_record_to_shard(
            staged_docs, (shard_lines, shard_entries), prof_shard, "profiles", prof_rec
        )
        cand_errs.extend(
            validate_catalog_doc({"models": [entry]}, schemas_dir / "models.json", slot_id)
        )
        batch_errors.extend(cand_errs)
        preview_rows.append(
            {
                "slot_id": slot_id,
                "provider": req.provider,
                "upstream_model": req.upstream_model,
                "canonical_lineage": cand["canonical_lineage"],
                "sample_count": cand["sample_count"],
                "pass_rate": cand["pass_rate"],
                "last_evaluated_at": cand.get("last_evaluated_at"),
                "target_shard": rel_posix(target_shard, ws),
                "validation_status": "blocked" if cand_errs else "valid",
                "errors": cand_errs,
            }
        )
    batch_errors.extend(validate_staged_docs(staged_docs, schemas_dir))
    return preview_rows, staged_docs, list(dict.fromkeys(batch_errors))


__all__ = [
    "load_json_doc",
    "rel_posix",
    "select_target_model_shard",
    "stage_batch_candidates",
    "validate_catalog_doc",
    "validate_staged_docs",
]
