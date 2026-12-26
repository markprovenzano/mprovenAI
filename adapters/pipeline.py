"""Thin public facade for the dynamic data-driven SYS-001 end-to-end pipeline."""

from __future__ import annotations

from adapters.pipeline_parts import (
    PipelineRequest,
    build_pipeline_golden_trace,
    catalog_tree_fingerprint,
    format_pipeline_summary,
    load_warehouse_slot_signals,
    resolve_task_class_sla,
    run_e2e_pipeline,
    select_pipeline_route,
)

__all__ = [
    "PipelineRequest",
    "build_pipeline_golden_trace",
    "catalog_tree_fingerprint",
    "format_pipeline_summary",
    "load_warehouse_slot_signals",
    "resolve_task_class_sla",
    "run_e2e_pipeline",
    "select_pipeline_route",
]
