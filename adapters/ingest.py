"""Source-agnostic modular catalog candidate batch ingestion engine and CLI.

Lives strictly outside ``src/mprovenAI/`` under ``adapters/`` so core harness and
pure projection modules keep zero imports from external ingestion adapters.
Sanitizes candidate entries from any pluggable source (NotebookLM, Gemini Desktop,
manual JSON, or future UI uploads), blocks exact and near-duplicate entries
deterministically, delegates Draft 2020-12 and cross-catalog checks to
``validate_catalog_entry_onboarding_batch``, and stages accepted ``planned``
entries atomically when ``--apply`` is passed.

Focused helpers live under ``adapters/ingest_parts`` and stay re-exported here.
"""

from adapters.ingest_parts import (
    DEFAULT_NEAR_DUPLICATE_THRESHOLD,
    DEFAULT_SIMILARITY_WARNING_THRESHOLD,
    PLANNED_SHARD_FILENAME,
    SUPPORTED_INGEST_ENTITIES,
    EntityCatalogSpec,
    build_ingest_arg_parser,
    check_candidate_duplicates,
    compute_entry_similarity,
    extract_batch_candidates,
    format_ingest_summary,
    infer_entity_type_from_entry,
    ingest_candidate_batch,
    load_candidate_batch,
    main,
    normalize_label,
    normalize_source_label,
    plan_model_companion_additions,
    render_ingestion_contract,
    resolve_entity_type,
    sanitize_candidate_entry,
    summarize_planned_companions,
    synthesize_model_capability_record,
    synthesize_model_onboarding_profile,
    tokenize_text,
    write_ingestion_contract,
    write_model_companions_atomically,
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
    "normalize_label",
    "normalize_source_label",
    "plan_model_companion_additions",
    "render_ingestion_contract",
    "resolve_entity_type",
    "sanitize_candidate_entry",
    "summarize_planned_companions",
    "synthesize_model_capability_record",
    "synthesize_model_onboarding_profile",
    "tokenize_text",
    "write_ingestion_contract",
    "write_model_companions_atomically",
]

if __name__ == "__main__":
    raise SystemExit(main())
