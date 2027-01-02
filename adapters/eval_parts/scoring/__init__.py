"""Eval metrics, digests, scoreboards, Pareto frontiers, baselines, snapshots, and provenance."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .baseline import build_benchmark_summary, compare_eval_baseline  # noqa: F401
    from .checker_scoring import (  # noqa: F401
        estimate_vram_eviction_penalty_ms,
        rank_checker_candidates,
        score_checker_candidate,
        select_ready_diverse_checker,
    )
    from .digest import (  # noqa: F401
        EMPTY_SUMMARY_BUCKET,
        build_routing_feedback_snapshot,
        derive_actionable_recommendations,
        digest_trajectory_jsonl,
        format_actionable_scoreboard,
        summarize_sweep_results,
        write_routing_feedback_json,
    )
    from .metrics import (  # noqa: F401
        checker_fault_metric_fields,
        extract_run_metric,
        passing_latency_ms,
        trajectory_to_run_record,
    )
    from .pareto import calibrate_multi_judge_bias, finops_rows, pareto_frontier  # noqa: F401
    from .public_snapshot import export_public_snapshot  # noqa: F401
    from .report_finalize import finalize_sweep_report  # noqa: F401
    from .taxonomy import build_failure_taxonomy  # noqa: F401
    from .version_provenance import (  # noqa: F401
        attach_run_version_provenance,
        build_baseline_version_fingerprint,
        build_version_provenance,
        compute_dataset_revision,
        compute_prompt_template_hash,
        detect_version_drift,
    )

_LAZY_MODULE_EXPORTS: dict[str, str] = {
    "adapters.eval_parts.scoring.baseline": "build_benchmark_summary compare_eval_baseline",
    "adapters.eval_parts.scoring.checker_scoring": (
        "estimate_vram_eviction_penalty_ms rank_checker_candidates "
        "score_checker_candidate select_ready_diverse_checker"
    ),
    "adapters.eval_parts.scoring.digest": (
        "EMPTY_SUMMARY_BUCKET build_routing_feedback_snapshot "
        "derive_actionable_recommendations digest_trajectory_jsonl "
        "format_actionable_scoreboard summarize_sweep_results write_routing_feedback_json"
    ),
    "adapters.eval_parts.scoring.metrics": (
        "checker_fault_metric_fields extract_run_metric passing_latency_ms trajectory_to_run_record"
    ),
    "adapters.eval_parts.scoring.pareto": "calibrate_multi_judge_bias finops_rows pareto_frontier",
    "adapters.eval_parts.scoring.public_snapshot": "export_public_snapshot",
    "adapters.eval_parts.scoring.report_finalize": "finalize_sweep_report",
    "adapters.eval_parts.scoring.taxonomy": "build_failure_taxonomy",
    "adapters.eval_parts.scoring.version_provenance": (
        "attach_run_version_provenance build_baseline_version_fingerprint "
        "build_version_provenance compute_dataset_revision compute_prompt_template_hash "
        "detect_version_drift"
    ),
}

_EXPORT_TO_MODULE: dict[str, str] = {
    symbol: module_name
    for module_name, symbols in _LAZY_MODULE_EXPORTS.items()
    for symbol in symbols.split()
}

__all__: list[str] = sorted(_EXPORT_TO_MODULE)  # noqa: PLE0605


def __getattr__(name: str) -> Any:
    """Resolve and cache scoring subpackage exports lazily."""
    module_name = _EXPORT_TO_MODULE.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Return sorted module attributes including all lazy re-exports."""
    return sorted({*globals(), *__all__})
