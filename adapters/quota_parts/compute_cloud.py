"""Thin top-level facade for headroom-aware compute-cloud scoring, failover, and bench."""

from __future__ import annotations

from adapters.quota_parts.compute_cloud_bench import (
    attach_compute_cloud_doctor_report,
    build_provider_model_bench,
    format_compute_cloud_bench,
)
from adapters.quota_parts.compute_cloud_headroom import slot_headroom_ratio
from adapters.quota_parts.compute_cloud_policy import load_compute_cloud_policy
from adapters.quota_parts.compute_cloud_scoring import (
    compute_candidate_cloud_score,
    failover_cooling_lineage_host,
    rank_slots_with_compute_cloud,
    resolve_lineage_host_alternatives,
)

__all__ = [
    "attach_compute_cloud_doctor_report",
    "build_provider_model_bench",
    "compute_candidate_cloud_score",
    "failover_cooling_lineage_host",
    "format_compute_cloud_bench",
    "load_compute_cloud_policy",
    "rank_slots_with_compute_cloud",
    "resolve_lineage_host_alternatives",
    "slot_headroom_ratio",
]
