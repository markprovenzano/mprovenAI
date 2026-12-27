"""Focused helpers for the dynamic data-driven SYS-001 end-to-end pipeline."""

from .branching import route_bounded_branch_slices, run_routed_bounded_branching
from .receipt import (
    build_pipeline_golden_trace,
    catalog_tree_fingerprint,
    format_pipeline_summary,
)
from .routing import (
    load_warehouse_slot_signals,
    resolve_task_class_sla,
    select_pipeline_route,
)
from .runner import PipelineRequest, run_e2e_pipeline
from .task_graph_runner import route_task_graph_wave, run_task_graph_in_worktrees
from .worktree_bridge import (
    EphemeralWorktree,
    apply_verified_deltas_atomic,
    cleanup_ephemeral_worktree,
    collect_worktree_file_deltas,
    create_ephemeral_worktree,
)

__all__ = [
    "EphemeralWorktree",
    "PipelineRequest",
    "apply_verified_deltas_atomic",
    "build_pipeline_golden_trace",
    "catalog_tree_fingerprint",
    "cleanup_ephemeral_worktree",
    "collect_worktree_file_deltas",
    "create_ephemeral_worktree",
    "format_pipeline_summary",
    "load_warehouse_slot_signals",
    "resolve_task_class_sla",
    "route_bounded_branch_slices",
    "route_task_graph_wave",
    "run_e2e_pipeline",
    "run_routed_bounded_branching",
    "run_task_graph_in_worktrees",
    "select_pipeline_route",
]
