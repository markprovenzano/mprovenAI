"""Declarative canonical model-lineage normalization (re-exported from Layer 0)."""

from __future__ import annotations

from adapters.contract_parts.lineage import (
    DEFAULT_LINEAGE_POLICY_PATH,
    ModelLineagePolicy,
    canonical_model_family,
    canonical_provider_key,
    derive_runtime_host,
    evaluate_slot_pair_diversity,
    is_local_runtime_host,
    is_same_model_family,
    is_same_model_lineage,
    load_model_lineage_policy,
    normalize_model_lineage,
    resolve_slot_family,
    resolve_slot_lineage,
)

__all__ = [
    "DEFAULT_LINEAGE_POLICY_PATH",
    "ModelLineagePolicy",
    "canonical_model_family",
    "canonical_provider_key",
    "derive_runtime_host",
    "evaluate_slot_pair_diversity",
    "is_local_runtime_host",
    "is_same_model_family",
    "is_same_model_lineage",
    "load_model_lineage_policy",
    "normalize_model_lineage",
    "resolve_slot_family",
    "resolve_slot_lineage",
]
