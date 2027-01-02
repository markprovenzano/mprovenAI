"""Offline / Sleep Window Drain subpackage with PEP 562 lazy exports."""

from __future__ import annotations

from importlib import import_module
from typing import Any

_LAZY_EXPORTS: dict[str, str] = {
    "adapters.quota_engine.drain.discovery": (
        "collect_drain_discovery_candidates merge_discovered_lanes"
    ),
    "adapters.quota_engine.drain.funnel": (
        "DiscoveryFunnelState DrainWaveState append_brief_discovery_sections "
        "finalize_drain_metrics load_real_work_suite_ids load_screen_suite_id "
        "query_drain_graduation_eligible run_discovered_calibrate_funnel"
    ),
    "adapters.quota_engine.drain.helpers": (
        "diverse_checker_for_slot is_scarce_quota pick_budget_window slot_canonical_provider"
    ),
    "adapters.quota_engine.drain.modes": (
        "DEFAULT_DRAIN_TRACE_LOG DrainJobRunner build_default_drain_job_runner "
        "format_drain_plan format_morning_brief_markdown is_drain_session_active "
        "project_drain_warehouse select_eligible_drain_models write_morning_brief_file"
    ),
    "adapters.quota_engine.drain.budget_ledger": (
        "SessionBudgetLedger transition_item_after_reset"
    ),
    "adapters.quota_engine.drain.outcomes": "DrainOutcome parse_drain_outcome",
    "adapters.quota_engine.drain.pacing": (
        "budget_scope_key_for_item classify_standard_wave_pacing "
        "compute_proportional_budget load_bootstrap_sample_floor "
        "load_warehouse_sample_counts lookup_model_sample_count "
        "plan_cloud_lane_bucket rpm_only_pacing window_duration_seconds_for_reset"
    ),
    "adapters.quota_engine.drain.planner": (
        "DEFAULT_DRAIN_REPORTS_DIR add_drain_parser build_drain_plan handle_drain "
        "parse_drain_window run_drain_session"
    ),
    "adapters.quota_engine.drain.runner": "execute_drain_waves run_drain_wave_item",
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
