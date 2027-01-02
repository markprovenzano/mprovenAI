"""Eval case generation, coverage targeting, local batching, variants, and exploration."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .cases import (  # noqa: F401
        DEFAULT_MAX_CASES,
        DEFAULT_ROLES_CATALOG_PATH,
        DEFAULT_SKILLS_CATALOG_PATH,
        build_eval_cases,
        schedule_sweep_jobs,
    )
    from .coverage import CellCoverage, CoverageSnapshot, load_eval_coverage  # noqa: F401
    from .dimension_ranking import (  # noqa: F401
        pick_sweep_checker,
        prepare_sweep_job,
        replacement_checker,
    )
    from .discovery_allocation import (  # noqa: F401
        compute_dynamic_discovery_allocation,
        resolve_exploration_allocation,
    )
    from .exploration import plan_exploration_rotation  # noqa: F401
    from .exploration_pools import build_provider_pools, format_exploration_line  # noqa: F401
    from .explore_state import (  # noqa: F401
        DEGRADED_COOLDOWN_SECONDS,
        active_degraded_cooldown_keys,
        load_explore_state,
        long_cooling_slot_ids,
        parse_capacity_split,
        record_degraded_cooldown,
        save_explore_state,
        sync_degraded_cooldowns_from_runs,
    )
    from .local_schedule import (  # noqa: F401
        group_local_jobs_by_model,
        partition_local_wall_clock_budget,
    )
    from .targeting import (  # noqa: F401
        apply_coverage_targeting_to_jobs,
        resolve_targeting_mode,
    )
    from .variants import (  # noqa: F401
        format_variant_label,
        isolate_variant_slot,
        parse_variant_specs,
        variant_step_name,
    )

_LAZY_MODULE_EXPORTS: dict[str, str] = {
    "adapters.eval_parts.scheduling.cases": (
        "DEFAULT_MAX_CASES DEFAULT_ROLES_CATALOG_PATH DEFAULT_SKILLS_CATALOG_PATH "
        "build_eval_cases schedule_sweep_jobs"
    ),
    "adapters.eval_parts.scheduling.coverage": ("CellCoverage CoverageSnapshot load_eval_coverage"),
    "adapters.eval_parts.scheduling.dimension_ranking": (
        "pick_sweep_checker prepare_sweep_job replacement_checker"
    ),
    "adapters.eval_parts.scheduling.discovery_allocation": (
        "compute_dynamic_discovery_allocation resolve_exploration_allocation"
    ),
    "adapters.eval_parts.scheduling.exploration": "plan_exploration_rotation",
    "adapters.eval_parts.scheduling.exploration_pools": (
        "build_provider_pools format_exploration_line"
    ),
    "adapters.eval_parts.scheduling.explore_state": (
        "DEGRADED_COOLDOWN_SECONDS active_degraded_cooldown_keys load_explore_state "
        "long_cooling_slot_ids parse_capacity_split record_degraded_cooldown save_explore_state "
        "sync_degraded_cooldowns_from_runs"
    ),
    "adapters.eval_parts.scheduling.local_schedule": (
        "group_local_jobs_by_model partition_local_wall_clock_budget"
    ),
    "adapters.eval_parts.scheduling.targeting": (
        "apply_coverage_targeting_to_jobs resolve_targeting_mode"
    ),
    "adapters.eval_parts.scheduling.variants": (
        "format_variant_label isolate_variant_slot parse_variant_specs variant_step_name"
    ),
}

_EXPORT_TO_MODULE: dict[str, str] = {
    symbol: module_name
    for module_name, symbols in _LAZY_MODULE_EXPORTS.items()
    for symbol in symbols.split()
}

__all__: list[str] = sorted(_EXPORT_TO_MODULE)  # noqa: PLE0605


def __getattr__(name: str) -> Any:
    """Resolve and cache scheduling subpackage exports lazily."""
    module_name = _EXPORT_TO_MODULE.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Return sorted module attributes including all lazy re-exports."""
    return sorted({*globals(), *__all__})
