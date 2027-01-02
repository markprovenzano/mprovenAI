"""Focused eval-sweep infra faults, failure reasons, quarantine, and runtime exclusions."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .checker_faults import (  # noqa: F401
        checker_fault_from_trajectory,
        checker_infra_active,
        gates_only_diversity_block,
        report_has_failure,
        verdict_is_valid,
    )
    from .failure_reasons import (  # noqa: F401
        classify_concrete_failure_reason,
        extract_http_diagnostics,
    )
    from .infra_faults import (  # noqa: F401
        CHECKER_INFRA_IDS,
        is_infra_fault_metric,
        is_neutral_reward_metric,
    )
    from .metric_builders import (  # noqa: F401
        build_checker_unavailable_metric,
        build_skipped_cooling_metric,
        build_timeout_metric,
        check_job_pool_cooldown,
        find_catalog_slot_entry,
    )
    from .quarantine import (  # noqa: F401
        build_slot_feedback_rows,
        is_dead_model_error,
        is_transient_error,
        slot_quarantine_state,
    )
    from .runtime_exclusions import (  # noqa: F401
        active_runtime_exclusion_keys,
        record_runtime_exclusion,
    )

_LAZY_MODULE_EXPORTS: dict[str, str] = {
    "adapters.eval_parts.faults.checker_faults": (
        "checker_fault_from_trajectory checker_infra_active gates_only_diversity_block "
        "report_has_failure verdict_is_valid"
    ),
    "adapters.eval_parts.faults.failure_reasons": (
        "classify_concrete_failure_reason extract_http_diagnostics"
    ),
    "adapters.eval_parts.faults.infra_faults": (
        "CHECKER_INFRA_IDS is_infra_fault_metric is_neutral_reward_metric"
    ),
    "adapters.eval_parts.faults.metric_builders": (
        "build_checker_unavailable_metric build_skipped_cooling_metric build_timeout_metric "
        "check_job_pool_cooldown find_catalog_slot_entry"
    ),
    "adapters.eval_parts.faults.quarantine": (
        "build_slot_feedback_rows is_dead_model_error is_transient_error slot_quarantine_state"
    ),
    "adapters.eval_parts.faults.runtime_exclusions": (
        "active_runtime_exclusion_keys record_runtime_exclusion"
    ),
}

_EXPORT_TO_MODULE: dict[str, str] = {
    symbol: module_name
    for module_name, symbols in _LAZY_MODULE_EXPORTS.items()
    for symbol in symbols.split()
}

__all__: list[str] = sorted(_EXPORT_TO_MODULE)  # noqa: PLE0605


def __getattr__(name: str) -> Any:
    """Resolve and cache faults subpackage exports lazily."""
    module_name = _EXPORT_TO_MODULE.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Return sorted module attributes including all lazy re-exports."""
    return sorted({*globals(), *__all__})
