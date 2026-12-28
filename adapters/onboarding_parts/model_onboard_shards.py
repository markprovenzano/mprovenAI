"""Provider-aware model shard selection and 3NF catalog batch staging helpers."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.ingest_parts.companion_synth import (
    synthesize_model_capability_record,
    synthesize_model_onboarding_profile,
)
from adapters.ingest_parts.companions import (
    MODEL_CAPABILITIES_CATALOG,
    ONBOARDING_PROFILES_CATALOG,
)
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.runtime_policy import scan_payload_sensitive_data
from mprovenAI.harness.validate import load_schema, validate_payload

_PROVIDER_SCOPED_SHARDS: dict[str, str] = {"nvidia_nim": "04_nvidia_nim_candidate_slots.json"}
_DEFAULT_MAX_SHARD_LINES = 700
_ENTRY_LINE_RESERVE = 80


def _models_max_shard_lines(workspace: Path) -> int:
    meta_path = workspace / "catalogs" / "meta.json"
    if not meta_path.is_file():
        return _DEFAULT_MAX_SHARD_LINES
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _DEFAULT_MAX_SHARD_LINES
    for entry in meta.get("catalog_registry") or ():
        if isinstance(entry, Mapping) and entry.get("catalog_file") == "models.json":
            cur = entry.get("curation_policy")
            if isinstance(cur, Mapping) and isinstance(cur.get("max_recommended_lines"), int):
                return int(cur["max_recommended_lines"])
    return _DEFAULT_MAX_SHARD_LINES


def _has_line_headroom(path: Path, *, max_lines: int, projected_extra_lines: int = 0) -> bool:
    current = len(path.read_text(encoding="utf-8").splitlines()) if path.is_file() else 0
    return (current + projected_extra_lines + _ENTRY_LINE_RESERVE) <= max_lines


def select_target_model_shard(
    workspace: Path,
    *,
    is_local: bool,
    provider: str | None = None,
    projected_extra_lines: int = 0,
) -> Path:
    """Choose a provider-appropriate ``catalogs/models/`` shard with line-cap headroom."""
    models_dir = workspace / "catalogs" / "models"
    if not models_dir.is_dir():
        return workspace / "catalogs" / "models.json"
    max_lines = _models_max_shard_lines(workspace)
    prov = (provider or "").strip().lower()
    preferred: tuple[str, ...]
    if is_local:
        preferred = ("02_workstation_and_direct_slots.json", "01_core_slots.json")
        overflow_suffix = "graduated_local_slots"
    elif scoped := _PROVIDER_SCOPED_SHARDS.get(prov):
        preferred = (scoped,)
        overflow_suffix = "graduated_cloud_slots"
    else:
        preferred = ("03_cloud_provider_slots.json",)
        overflow_suffix = "graduated_cloud_slots"
    for name in preferred:
        candidate = models_dir / name
        if candidate.is_file() and _has_line_headroom(
            candidate, max_lines=max_lines, projected_extra_lines=projected_extra_lines
        ):
            return candidate
    for idx in range(5, 99):
        candidate = models_dir / f"{idx:02d}_{overflow_suffix}.json"
        if not candidate.is_file() or _has_line_headroom(
            candidate, max_lines=max_lines, projected_extra_lines=projected_extra_lines
        ):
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


def validate_staged_docs(
    staged_docs: Mapping[Path, dict[str, Any]],
    schemas_dir: Path,
    cap_path: Path,
    prof_path: Path,
) -> list[str]:
    """Validate all staged 3NF catalog files against their respective Draft 2020-12 schemas."""
    errors: list[str] = []
    for path, doc in staged_docs.items():
        if path == cap_path:
            schema_p = schemas_dir / MODEL_CAPABILITIES_CATALOG
        elif path == prof_path:
            schema_p = schemas_dir / ONBOARDING_PROFILES_CATALOG
        else:
            schema_p = schemas_dir / "models.json"
        errors.extend(validate_catalog_doc(doc, schema_p, path.name))
    return errors


def _disambiguate_slot_id(base_id: str, seen_ids: set[str]) -> str:
    if base_id not in seen_ids:
        return base_id
    idx = 2
    while f"{base_id}_{idx}" in seen_ids:
        idx += 1
    return f"{base_id}_{idx}"


def stage_batch_candidates(
    ws: Path,
    eligible: Sequence[Mapping[str, Any]],
    *,
    existing_models: list[dict[str, Any]],
    secret_backend: str | None,
) -> tuple[list[dict[str, Any]], dict[Path, dict[str, Any]], list[str]]:
    """Synthesize and validate a batch of warehouse-verified slots and 3NF companions."""
    from .model_onboard_synth import ModelOnboardRequest, synthesize_model_entry  # noqa: PLC0415

    cat_dir, schemas_dir = ws / "catalogs", ws / "catalogs" / "schemas"
    cap_path = cat_dir / MODEL_CAPABILITIES_CATALOG
    prof_path = cat_dir / ONBOARDING_PROFILES_CATALOG
    staged_docs: dict[Path, dict[str, Any]] = {
        cap_path: load_json_doc(cap_path, "model_capabilities"),
        prof_path: load_json_doc(prof_path, "profiles"),
    }
    shard_added: dict[Path, int] = {}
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
        first_shard = select_target_model_shard(ws, is_local=is_local, provider=req.provider)
        target_shard = select_target_model_shard(
            ws,
            is_local=is_local,
            provider=req.provider,
            projected_extra_lines=shard_added.get(first_shard, 0),
        )
        sdoc = staged_docs.setdefault(target_shard, load_json_doc(target_shard, "models"))
        sdoc["models"] = [*list(sdoc.get("models") or ()), entry]
        shard_added[target_shard] = shard_added.get(target_shard, 0) + len(
            json.dumps(entry, indent=2).splitlines()
        )
        staged_docs[cap_path]["model_capabilities"].append(
            synthesize_model_capability_record(entry)
        )
        staged_docs[prof_path]["profiles"].append(synthesize_model_onboarding_profile(entry))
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
    batch_errors.extend(validate_staged_docs(staged_docs, schemas_dir, cap_path, prof_path))
    return preview_rows, staged_docs, list(dict.fromkeys(batch_errors))


__all__ = [
    "load_json_doc",
    "rel_posix",
    "select_target_model_shard",
    "stage_batch_candidates",
    "validate_catalog_doc",
    "validate_staged_docs",
]
