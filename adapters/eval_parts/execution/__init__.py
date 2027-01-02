"""Eval sweep runner, job execution, slow-lane isolation, admission, policy, and modality."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .admission_gate import (  # noqa: F401
        collect_bucket_series,
        evaluate_job_admission,
        resolve_sweep_admission_controller,
    )
    from .job_guards import (  # noqa: F401
        CheckerHealth,
        SlotFaultShortCircuit,
        build_job_budget_tracker,
        enrich_trajectory_for_case,
        rollup_job_budget,
    )
    from .jobs import run_scheduled_jobs  # noqa: F401
    from .modality import (  # noqa: F401
        classify_model_lifecycle_state,
        classify_model_modality,
        collect_deferred_modality_models,
        is_chat_capable_model,
    )
    from .pool_constraints import is_quota_constrained_slot, slot_pool_key  # noqa: F401
    from .runner import (  # noqa: F401
        DEFAULT_EVAL_HARNESS_ID,
        DEFAULT_MAX_CONCURRENCY,
        RATE_LIMIT_STATUS_CODE,
        VALID_SWEEP_SCOPES,
        DoctorRunner,
        GateLoopRunner,
        discover_sweep_slots,
        run_eval_sweep,
    )
    from .runtime_policy import (  # noqa: F401
        CoverageTargetingPolicy,
        EvalRuntimePolicy,
        load_coverage_targeting_policy,
        load_eval_runtime_policy,
    )
    from .slow_lane import (  # noqa: F401
        SlowLaneGate,
        invoke_with_job_timeout,
        record_slot_timeout_cooldown,
        timeout_cooldown_key,
    )

_LAZY_MODULE_EXPORTS: dict[str, str] = {
    "adapters.eval_parts.execution.admission_gate": (
        "collect_bucket_series evaluate_job_admission resolve_sweep_admission_controller"
    ),
    "adapters.eval_parts.execution.job_guards": (
        "CheckerHealth SlotFaultShortCircuit build_job_budget_tracker "
        "enrich_trajectory_for_case rollup_job_budget"
    ),
    "adapters.eval_parts.execution.jobs": "run_scheduled_jobs",
    "adapters.eval_parts.execution.modality": (
        "classify_model_lifecycle_state classify_model_modality "
        "collect_deferred_modality_models is_chat_capable_model"
    ),
    "adapters.eval_parts.execution.pool_constraints": "is_quota_constrained_slot slot_pool_key",
    "adapters.eval_parts.execution.runner": (
        "DEFAULT_EVAL_HARNESS_ID DEFAULT_MAX_CONCURRENCY RATE_LIMIT_STATUS_CODE "
        "VALID_SWEEP_SCOPES DoctorRunner GateLoopRunner discover_sweep_slots run_eval_sweep"
    ),
    "adapters.eval_parts.execution.runtime_policy": (
        "CoverageTargetingPolicy EvalRuntimePolicy load_coverage_targeting_policy "
        "load_eval_runtime_policy"
    ),
    "adapters.eval_parts.execution.slow_lane": (
        "SlowLaneGate invoke_with_job_timeout record_slot_timeout_cooldown timeout_cooldown_key"
    ),
}

_EXPORT_TO_MODULE: dict[str, str] = {
    symbol: module_name
    for module_name, symbols in _LAZY_MODULE_EXPORTS.items()
    for symbol in symbols.split()
}

__all__: list[str] = sorted(_EXPORT_TO_MODULE)  # noqa: PLE0605


def __getattr__(name: str) -> Any:
    """Resolve and cache execution subpackage exports lazily."""
    module_name = _EXPORT_TO_MODULE.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Return sorted module attributes including all lazy re-exports."""
    return sorted({*globals(), *__all__})
