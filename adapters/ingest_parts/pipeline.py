"""Source-agnostic catalog candidate batch ingestion pipeline."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.ingest_parts.companions import (
    plan_model_companion_additions,
    summarize_planned_companions,
    write_model_companions_atomically,
)
from adapters.ingest_parts.dedup import (
    DEFAULT_NEAR_DUPLICATE_THRESHOLD,
    DEFAULT_SIMILARITY_WARNING_THRESHOLD,
    check_candidate_duplicates,
)
from adapters.ingest_parts.sanitizer import (
    extract_batch_candidates,
    load_candidate_batch,
    sanitize_candidate_entry,
)
from adapters.ingest_parts.specs import (
    SUPPORTED_INGEST_ENTITIES,
    EntityCatalogSpec,
    normalize_source_label,
)
from adapters.ingest_parts.writer import (
    PLANNED_SHARD_FILENAME,
    build_blocked_batch_report,
    build_ingest_report,
    write_accepted_candidates_atomically,
)
from mprovenAI.harness.catalog_hygiene import (
    load_catalog_payload,
    validate_catalog_entry_onboarding_batch,
)
from mprovenAI.harness.runtime_policy import redact_sensitive_text


def _build_onboarding_record(
    spec: EntityCatalogSpec, entry: Mapping[str, Any], *, source: str
) -> dict[str, Any]:
    """Wrap one sanitized candidate entry in a strict ``catalog_entry_onboarding`` record."""
    raw_maturity = str(entry.get("schema_maturity", "provisional")).strip()
    maturity = raw_maturity if raw_maturity in {"stable", "provisional"} else "provisional"
    return {
        "target_catalog": spec.target_catalog,
        "entry_id": str(entry.get(spec.id_field, "")).strip(),
        "target_status": "planned",
        "entry_payload": dict(entry),
        "provenance": {
            "submitted_by": f"ingest:{source}",
            "source": "batch_onboarding",
            "source_ref": f"source:{source}",
        },
        "entry_kind": spec.entry_kind,
        "onboarding_stage": "candidate",
        "schema_maturity": maturity,
    }


def _retired_model_peers(workspace_root: Path) -> list[dict[str, Any]]:
    """Load retired model tombstones as dedup peers to prevent re-discovery churn."""
    retired_path = workspace_root / "catalogs" / "models_retired.json"
    if not retired_path.is_file():
        return []
    data, err = load_catalog_payload(retired_path)
    if err is not None or not isinstance(data, Mapping):
        return []
    raw = data.get("retired_models")
    if not isinstance(raw, list):
        return []
    peers: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        slot_id = str(item.get("slot_id") or "").strip()
        if not slot_id:
            continue
        peers.append(
            {
                "model_id": slot_id,
                "provider": str(item.get("provider") or "").strip(),
                "upstream_model": str(item.get("upstream_model") or "").strip(),
                "description": str(item.get("retired_reason") or "").strip(),
            }
        )
    return peers


def _load_existing_entries(
    workspace_root: Path, entity_types: set[str]
) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    """Load existing catalog entries per entity type via ``load_catalog_payload``."""
    by_type: dict[str, list[dict[str, Any]]] = {}
    errors: list[str] = []
    for entity_type in sorted(entity_types):
        spec = SUPPORTED_INGEST_ENTITIES[entity_type]
        data, load_err = load_catalog_payload(workspace_root / "catalogs" / spec.target_catalog)
        if load_err is not None or data is None:
            errors.append(load_err or f"Unable to load catalog {spec.target_catalog}.")
            by_type[entity_type] = []
            continue
        raw_items = data.get(spec.collection_key, [])
        entries = [dict(item) for item in raw_items if isinstance(item, Mapping)]
        if entity_type == "models":
            entries.extend(_retired_model_peers(workspace_root))
        by_type[entity_type] = entries
    return by_type, errors


def _rejected_entry(
    index: int,
    entity_type: str,
    entry_id: str,
    reasons: Sequence[str],
    **extra: Any,
) -> dict[str, Any]:
    """Build one compact rejected-entry dictionary."""
    return {
        "index": index,
        "entity_type": entity_type,
        "entry_id": entry_id,
        "reasons": list(reasons),
        **extra,
    }


def _stage_sanitized_and_deduped(  # noqa: PLR0913
    extracted: Sequence[Mapping[str, Any]],
    *,
    existing_by_type: Mapping[str, Sequence[Mapping[str, Any]]],
    source: str,
    near_duplicate_threshold: float,
    similarity_warning_threshold: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Sanitize candidates and check exact/near duplicates against catalog and batch peers."""
    staged, rejected, warnings = [], [], []
    accepted_peers: dict[str, list[dict[str, Any]]] = {}
    for cand in extracted:
        etype = str(cand["entity_type"])
        sanitized = sanitize_candidate_entry(
            etype, cand["raw_entry"], source=source, index=int(cand["index"])
        )
        if not sanitized["safe"] or not isinstance(sanitized["sanitized_entry"], dict):
            rejected.append(
                _rejected_entry(
                    sanitized["index"], etype, sanitized["entry_id"], sanitized["reasons"]
                )
            )
            continue
        entry = sanitized["sanitized_entry"]
        dedup = check_candidate_duplicates(
            etype,
            entry,
            existing_by_type.get(etype, ()),
            batch_entries=accepted_peers.get(etype, ()),
            near_duplicate_threshold=near_duplicate_threshold,
            warning_threshold=similarity_warning_threshold,
        )
        if dedup["blocked"]:
            rejected.append(
                _rejected_entry(
                    sanitized["index"],
                    etype,
                    sanitized["entry_id"],
                    [str(dedup["reason"])],
                    match_type=dedup["match_type"],
                    matched_id=dedup["matched_id"],
                    similarity=dedup["similarity"],
                )
            )
            continue
        if isinstance(dedup.get("warning"), dict):
            warnings.append(dedup["warning"])
        accepted_peers.setdefault(etype, []).append(entry)
        staged.append(
            {
                "index": sanitized["index"],
                "entity_type": etype,
                "entry_id": sanitized["entry_id"],
                "entry": entry,
            }
        )
    return staged, rejected, warnings


def _validate_staged_records(
    staged: Sequence[Mapping[str, Any]], *, workspace_root: Path, source: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Validate staged candidates through ``validate_catalog_entry_onboarding_batch``."""
    if not staged:
        return [], []
    records = [
        _build_onboarding_record(
            SUPPORTED_INGEST_ENTITIES[str(item["entity_type"])], item["entry"], source=source
        )
        for item in staged
    ]
    outcome = validate_catalog_entry_onboarding_batch(records, base_dir=workspace_root)
    accepted, rejected = [], []
    for item, res in zip(staged, outcome.get("results", []), strict=False):
        if res.get("status") == "validated":
            accepted.append(dict(item))
        else:
            errs = [redact_sensitive_text(str(e), redact_pii=True) for e in res.get("errors", [])]
            rejected.append(
                _rejected_entry(
                    item["index"],
                    item["entity_type"],
                    item["entry_id"],
                    errs or ["Draft 2020-12 schema or cross-catalog validation failed."],
                )
            )
    return accepted, rejected


def _preflight_batch(
    batch_payload: Path | str | Mapping[str, Any],
    root: Path,
    near_dup: float,
    warn_thresh: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[dict[str, Any]]], str | None]:
    """Validate thresholds, parse batch, extract candidates, and load existing catalog entries."""
    if not (0.0 < near_dup <= 1.0) or not (0.0 < warn_thresh <= 1.0):
        return [], [], {}, "Similarity thresholds must fall within (0.0, 1.0]."
    loaded, load_err = load_candidate_batch(batch_payload)
    if load_err is not None or loaded is None:
        return [], [], {}, load_err or "Candidate batch could not be loaded."
    extracted, rejected = extract_batch_candidates(loaded)
    if not extracted and not rejected:
        return [], [], {}, "Candidate batch contains zero entries to ingest."
    existing_by_type, load_errors = _load_existing_entries(
        root, {str(item["entity_type"]) for item in extracted}
    )
    if load_errors:
        return [], [], {}, "; ".join(load_errors)
    return extracted, rejected, existing_by_type, None


def ingest_candidate_batch(  # noqa: PLR0913
    batch_payload: Path | str | Mapping[str, Any],
    *,
    workspace_root: Path = Path("."),
    source: str = "manual",
    apply: bool = False,
    near_duplicate_threshold: float = DEFAULT_NEAR_DUPLICATE_THRESHOLD,
    similarity_warning_threshold: float = DEFAULT_SIMILARITY_WARNING_THRESHOLD,
) -> dict[str, Any]:
    """Sanitize, deduplicate, validate, and optionally persist a candidate catalog batch."""
    clean_source, root = normalize_source_label(source), Path(workspace_root)
    extracted, rejected, existing_by_type, preflight_err = _preflight_batch(
        batch_payload, root, near_duplicate_threshold, similarity_warning_threshold
    )
    if preflight_err is not None:
        return build_blocked_batch_report(
            clean_source,
            preflight_err,
            apply,
            near_duplicate_threshold,
            similarity_warning_threshold,
        )

    staged, stage_rejected, warnings = _stage_sanitized_and_deduped(
        extracted,
        existing_by_type=existing_by_type,
        source=clean_source,
        near_duplicate_threshold=near_duplicate_threshold,
        similarity_warning_threshold=similarity_warning_threshold,
    )
    rejected.extend(stage_rejected)
    accepted, schema_rejected = _validate_staged_records(
        staged, workspace_root=root, source=clean_source
    )
    rejected.extend(schema_rejected)

    has_blocking = bool(rejected) or not accepted
    companion_plan: dict[str, list[dict[str, Any]]] = {}
    if not has_blocking:
        companion_plan, companion_errors = plan_model_companion_additions(root, accepted)
        if companion_errors:
            rejected.append(_rejected_entry(0, "models", "<companions>", companion_errors))
            has_blocking = True
            companion_plan = {}
    planned_companions = summarize_planned_companions(companion_plan)
    written: list[str] = []
    if apply and not has_blocking:
        written = write_accepted_candidates_atomically(root, accepted)
        written.extend(write_model_companions_atomically(root, companion_plan))
    catalogs_mutated = bool(written)
    status = "applied" if catalogs_mutated else ("validated" if not has_blocking else "blocked")
    return build_ingest_report(
        status=status,
        source=clean_source,
        accepted=accepted,
        rejected=rejected,
        warnings=warnings,
        dry_run=not apply,
        catalogs_mutated=catalogs_mutated,
        written_files=written,
        near_dup=near_duplicate_threshold,
        warn_thresh=similarity_warning_threshold,
        planned_companions=planned_companions,
    )


__all__ = ["PLANNED_SHARD_FILENAME", "ingest_candidate_batch"]
