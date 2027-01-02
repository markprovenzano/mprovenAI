"""Layer 6 Offline / Sleep Window Drain package with PEP 562 lazy public exports."""

from __future__ import annotations

from importlib import import_module
from typing import Any

_LAZY_EXPORTS: dict[str, str] = {
    "adapters.drain.execution.budget_ledger": (
        "SessionBudgetLedger read_item_window_used transition_item_after_reset"
    ),
    "adapters.drain.execution.funnel": (
        "DiscoveryFunnelState DrainWaveState finalize_drain_metrics "
        "load_real_work_suite_ids load_screen_suite_id query_drain_graduation_eligible "
        "run_discovered_calibrate_funnel"
    ),
    "adapters.drain.execution.modes": (
        "DEFAULT_DRAIN_TRACE_LOG DrainJobRunner build_default_drain_job_runner "
        "is_drain_session_active project_drain_warehouse select_eligible_drain_models"
    ),
    "adapters.drain.execution.outcomes": (
        "DrainOutcome did_run_invoke_provider parse_drain_outcome"
    ),
    "adapters.drain.execution.runner": "execute_drain_waves run_drain_wave_item",
    "adapters.drain.helpers": (
        "build_cloud_lane_item diverse_checker_for_slot group_items_by_lane "
        "is_drain_reset_blocked is_scarce_quota min_optional_float "
        "order_local_lanes_warm_first partition_drain_lanes pick_budget_window "
        "resolve_drain_worker_count slot_canonical_provider"
    ),
    "adapters.drain.planning.discovery": (
        "collect_drain_discovery_candidates merge_discovered_lanes"
    ),
    "adapters.drain.planning.pacing": (
        "budget_scope_key_for_item classify_standard_wave_pacing "
        "compute_proportional_budget load_bootstrap_sample_floor "
        "load_warehouse_sample_counts lookup_model_sample_count "
        "plan_cloud_lane_bucket rpm_only_pacing window_duration_seconds_for_reset"
    ),
    "adapters.drain.planning.planner": (
        "DEFAULT_DRAIN_REPORTS_DIR build_drain_plan parse_drain_window run_drain_session"
    ),
    "adapters.drain.planning.preflight": (
        "PREFLIGHT_OPT_KEYS build_sweep_control_opts did_drain_result_consume_call "
        "is_checker_fault_run is_checker_only_drain_result preflight_drain_cloud_credentials "
        "summarize_calibrate_runs summarize_funnel_runs"
    ),
    "adapters.drain.reporting.brief": (
        "append_brief_discovery_sections format_drain_plan "
        "format_morning_brief_markdown write_morning_brief_file"
    ),
    "adapters.drain.reporting.cli": "add_drain_parser handle_drain",
}

_SYMBOL_TO_MODULE: dict[str, str] = {
    sym: mod for mod, syms in _LAZY_EXPORTS.items() for sym in syms.split()
}

__all__: list[str] = sorted(_SYMBOL_TO_MODULE)  # noqa: PLE0605


def __getattr__(name: str) -> Any:
    """Resolve exported drain symbols lazily on first access."""
    mod_name = _SYMBOL_TO_MODULE.get(name)
    if mod_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(mod_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Return sorted module attributes including all lazy re-exports."""
    return sorted({*globals(), *__all__})
