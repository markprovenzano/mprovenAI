"""Unified SQLite quota engine, declarative provider quota catalog, and sleep-window drainer.

Uses PEP 562 lazy attribute resolution so importing any submodule stays free of circular imports.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

_LAZY_EXPORTS: dict[str, str] = {
    "adapters.quota_engine.catalog": (
        "DEFAULT_PROVIDER_QUOTAS_CATALOG_PATH EffectiveModelQuota HeaderMappingSpec "
        "LiveStatusProbeSpec ModelOverrideSpec OfflineDrainPolicy ProviderQuotaSpec "
        "ProviderQuotasCatalog QuotaWindowSpec ScarcityPolicy load_provider_quotas_catalog "
        "normalize_upstream_model_key parse_quota_cell parse_quota_cell_limit"
    ),
    "adapters.quota_engine.classifier": "QuotaFaultClassification classify_quota_fault",
    "adapters.quota_engine.clock_resets": (
        "format_reset_countdown_local next_window_reset_utc parse_duration_seconds "
        "parse_iso_utc parse_provider_reset_header resolve_timezone to_iso_utc utc_now"
    ),
    "adapters.quota_engine.compat_bridge": (
        "cached_provider_quotas_catalog clamp_outbound_max_tokens engine_slot_cooldown_detail "
        "engine_slot_headroom_and_signal is_provider_per_model "
        "provider_has_account_wide_windows reset_shared_quota_engine "
        "shared_quota_engine sync_exchange_to_engine"
    ),
    "adapters.quota_engine.drain_discovery": "collect_drain_discovery_candidates",
    "adapters.quota_engine.drain_funnel": (
        "DiscoveryFunnelState load_real_work_suite_ids load_screen_suite_id "
        "query_drain_graduation_eligible"
    ),
    "adapters.quota_engine.drain_planner": (
        "DEFAULT_DRAIN_REPORTS_DIR DrainJobRunner add_drain_parser build_drain_plan "
        "handle_drain parse_drain_window run_drain_session"
    ),
    "adapters.quota_engine.drain_runner": (
        "DEFAULT_DRAIN_TRACE_LOG build_default_drain_job_runner execute_drain_waves "
        "project_drain_warehouse"
    ),
    "adapters.quota_engine.engine": "QuotaAdmissionResult UnifiedQuotaEngine",
    "adapters.quota_engine.probes": (
        "DEFAULT_LIVE_PROBE_TIMEOUT_SECONDS probe_provider_live_quota"
    ),
    "adapters.quota_engine.report": (
        "attach_quota_doctor_report build_quota_report_payload format_drain_plan "
        "format_morning_brief_markdown format_quota_table"
    ),
    "adapters.quota_engine.sqlite_store": (
        "DEFAULT_RUNTIME_STATE_DB_PATH RUNTIME_STATE_DB_ENV_VAR "
        "RuntimeStateStore resolve_runtime_state_db_path"
    ),
}

_SYMBOL_TO_MODULE: dict[str, str] = {
    sym: mod for mod, syms in _LAZY_EXPORTS.items() for sym in syms.split()
}

__all__: list[str] = sorted(_SYMBOL_TO_MODULE)  # noqa: PLE0605


def __getattr__(name: str) -> Any:
    """Resolve exported quota-engine symbols lazily on first access."""
    mod_name = _SYMBOL_TO_MODULE.get(name)
    if mod_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(mod_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Return sorted module attributes including all lazy re-exports."""
    return sorted({*globals(), *__all__})
