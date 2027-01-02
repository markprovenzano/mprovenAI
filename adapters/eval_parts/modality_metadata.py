"""Vendor-agnostic provider ``/models`` metadata extraction (re-exported from Layer 0)."""

from __future__ import annotations

from adapters.contract_parts.modality_metadata import (
    classify_modality_from_metadata,
    extract_compact_model_metadata,
)

__all__ = [
    "classify_modality_from_metadata",
    "extract_compact_model_metadata",
]
