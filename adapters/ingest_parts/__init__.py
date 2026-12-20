"""Focused helpers backing ``adapters/ingest.py``."""

from adapters.ingest_parts.cli import build_ingest_arg_parser, format_ingest_summary, main
from adapters.ingest_parts.companions import (
    plan_model_companion_additions,
    summarize_planned_companions,
    synthesize_model_capability_record,
    synthesize_model_onboarding_profile,
    write_model_companions_atomically,
)
from adapters.ingest_parts.contract_export import (
    render_ingestion_contract,
    write_ingestion_contract,
)
from adapters.ingest_parts.dedup import (
    DEFAULT_NEAR_DUPLICATE_THRESHOLD,
    DEFAULT_SIMILARITY_WARNING_THRESHOLD,
    check_candidate_duplicates,
    compute_entry_similarity,
    normalize_label,
    tokenize_text,
)
from adapters.ingest_parts.pipeline import PLANNED_SHARD_FILENAME, ingest_candidate_batch
from adapters.ingest_parts.sanitizer import (
    SUPPORTED_INGEST_ENTITIES,
    EntityCatalogSpec,
    extract_batch_candidates,
    infer_entity_type_from_entry,
    load_candidate_batch,
    normalize_source_label,
    resolve_entity_type,
    sanitize_candidate_entry,
)

__all__ = [
    "DEFAULT_NEAR_DUPLICATE_THRESHOLD",
    "DEFAULT_SIMILARITY_WARNING_THRESHOLD",
    "PLANNED_SHARD_FILENAME",
    "SUPPORTED_INGEST_ENTITIES",
    "EntityCatalogSpec",
    "build_ingest_arg_parser",
    "check_candidate_duplicates",
    "compute_entry_similarity",
    "extract_batch_candidates",
    "format_ingest_summary",
    "infer_entity_type_from_entry",
    "ingest_candidate_batch",
    "load_candidate_batch",
    "main",
    "render_ingestion_contract",
    "write_ingestion_contract",
    "normalize_label",
    "normalize_source_label",
    "plan_model_companion_additions",
    "resolve_entity_type",
    "sanitize_candidate_entry",
    "summarize_planned_companions",
    "synthesize_model_capability_record",
    "synthesize_model_onboarding_profile",
    "tokenize_text",
    "write_model_companions_atomically",
]
