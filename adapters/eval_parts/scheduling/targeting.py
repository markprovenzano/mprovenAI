"""Coverage- and weakness-targeted eval scheduling and exploration prioritization."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.eval_parts.execution.runtime_policy import (
    CoverageTargetingPolicy,
    load_coverage_targeting_policy,
)
from adapters.eval_parts.scheduling.coverage import (
    CellCoverage,
    CoverageSnapshot,
    load_eval_coverage,
)
from adapters.eval_parts.scheduling.local_schedule import (
    enforce_pass1_local_fairness,
    filter_proven_jobs_atomic,
)

VALID_TARGETING_MODES: frozenset[str] = frozenset({"coverage", "uniform"})

_TIER_ZERO_SAMPLE_CHALLENGER = -1

_TIER_WEAK = 0

_TIER_UNDERSAMPLED = 1

_TIER_MODERATE = 2

_TIER_PROVEN = 3


def resolve_targeting_mode(
    requested: str | None,
    *,
    has_history: bool,
    explicit_slots: Sequence[str] = (),
    variant_specs: Sequence[tuple[str, str]] = (),
) -> str:
    """Resolve ``coverage`` vs ``uniform`` mode honoring explicit flags, pins, and history."""
    clean = (
        str(requested).strip().lower() if isinstance(requested, str) and requested.strip() else ""
    )
    if clean:
        if clean not in VALID_TARGETING_MODES:
            allowed = ", ".join(sorted(VALID_TARGETING_MODES))
            raise ValueError(f"targeting {requested!r} must be one of: {allowed}")
        return clean
    if explicit_slots or variant_specs:
        return "uniform"
    return "coverage" if has_history else "uniform"


def is_proven_strong(cell: CellCoverage | None, policy: CoverageTargetingPolicy) -> bool:
    """Return True when a cell has high completed samples and strong calibrated pass rate."""
    if cell is None:
        return False
    return (
        cell.samples >= policy.proven_min_samples
        and cell.pass_rate >= policy.proven_pass_rate_floor
        and not cell.needs_calibration
    )


def _is_challenger_or_local_tag(job: Mapping[str, Any], discovery: Mapping[str, Any]) -> bool:
    if bool(job.get("is_exploration_variant")):
        return True
    if str(job.get("upstream_model_override") or "").strip():
        return True
    local_slots = {str(s) for s in (discovery.get("all_ready_local_slots") or ())}
    return str(job.get("slot_id") or "").strip() in local_slots


def _cell_priority(
    cell: CellCoverage | None,
    policy: CoverageTargetingPolicy,
    *,
    is_challenger: bool = False,
    pass_index: int = 1,
) -> tuple[int, int]:
    """Classify a cell into ``(tier, sample_count)`` where lower values execute first."""
    if cell is None or cell.samples == 0:
        if is_challenger and pass_index == 1:
            return _TIER_ZERO_SAMPLE_CHALLENGER, 0
        return _TIER_UNDERSAMPLED, 0
    if cell.needs_calibration or cell.pass_rate < policy.proven_pass_rate_floor:
        return _TIER_WEAK, cell.samples
    if cell.samples < policy.under_sampled_threshold:
        return _TIER_UNDERSAMPLED, cell.samples
    if is_proven_strong(cell, policy):
        return _TIER_PROVEN, cell.samples
    return _TIER_MODERATE, cell.samples


def prioritize_provider_pools(
    explore_pools: Mapping[str, list[str]],
    base_slot_by_prov: Mapping[str, str],
    coverage: CoverageSnapshot | None,
) -> dict[str, list[str]]:
    """Order each provider's discovered candidates least-sampled-first in coverage mode."""
    if coverage is None or not coverage.has_history:
        return {prov: list(models) for prov, models in explore_pools.items()}
    ordered: dict[str, list[str]] = {}
    for prov, models in explore_pools.items():
        slot_id = base_slot_by_prov.get(prov, "")
        indexed = list(enumerate(models))
        indexed.sort(key=lambda pair: (coverage.model_sample_count(slot_id, pair[1]), pair[0]))
        ordered[prov] = [mid for _idx, mid in indexed]
    return ordered


def coverage_adjusted_explore_cap(  # noqa: PLR0913
    established_slots: Sequence[str],
    slot_upstreams: Mapping[str, str],
    coverage: CoverageSnapshot | None,
    *,
    base_explore_cap: int,
    max_candidates: int,
    policy: CoverageTargetingPolicy | None = None,
) -> int:
    """Shift freed capacity from proven established slots toward under-sampled exploration."""
    if coverage is None or not coverage.has_history or not established_slots:
        return base_explore_cap
    pol = policy or load_coverage_targeting_policy()
    proven_count = sum(
        1
        for sid in established_slots
        if is_proven_strong(coverage.cell(sid, slot_upstreams.get(sid), None, None), pol)
    )
    if proven_count <= 0:
        return base_explore_cap
    return min(max(1, int(max_candidates)), max(base_explore_cap, base_explore_cap + proven_count))


def _job_target_identity(
    job: Mapping[str, Any], discovery: Mapping[str, Any]
) -> tuple[str, str | None, str | None, str | None]:
    slot_id = str(job.get("slot_id") or "").strip()
    resolved_local = discovery.get("resolved_local_models") or {}
    upstreams = discovery.get("slot_upstream_models") or {}
    upstream = (
        str(job.get("upstream_model_override") or "").strip()
        or str(resolved_local.get(slot_id) or "").strip()
        or str(upstreams.get(slot_id) or "").strip()
        or None
    )
    raw_case = job.get("case")
    case: Mapping[str, Any] = raw_case if isinstance(raw_case, Mapping) else {}
    role_id = str(case.get("role_id") or "").strip() or None
    skill_id = str(case.get("skill_id") or "").strip() or None
    return slot_id, upstream, role_id, skill_id


def apply_coverage_targeting_to_jobs(  # noqa: PLR0913
    jobs: Sequence[Mapping[str, Any]],
    *,
    coverage: CoverageSnapshot,
    discovery: Mapping[str, Any],
    mode: str,
    policy: CoverageTargetingPolicy | None = None,
    remaining_wall_clock_ms: float | None = None,
    local_sample_counts: Mapping[Any, int] | None = None,
    feedback: Mapping[str, Any] | None = None,
    models_catalog: Any = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Prioritize zero-sample challengers and weak cells while preserving pass-1 local fairness."""
    if mode != "coverage" or not coverage.has_history:
        out = enforce_pass1_local_fairness(
            jobs,
            discovery=discovery,
            remaining_wall_clock_ms=remaining_wall_clock_ms,
            local_sample_counts=local_sample_counts,
            feedback=feedback,
            models_catalog=models_catalog,
        )
        return out, {
            "mode": mode,
            "coverage_source": coverage.source,
            "proven_throttled_jobs": 0,
            "benched_proven_items": 0,
            "zero_sample_targets": 0,
            "prioritized_weak_cells": 0,
            "prioritized_undersampled_cells": 0,
            "catalogs_mutated": False,
        }
    pol = policy or load_coverage_targeting_policy()
    scored: list[tuple[tuple[int, int, int, int], dict[str, Any], int]] = []
    weak_count = undersampled_count = 0
    zero_targets: set[str] = set()
    for idx, raw in enumerate(jobs):
        job = dict(raw)
        sid, up, role_id, skill_id = _job_target_identity(job, discovery)
        cell = coverage.cell(sid, up, role_id, skill_id)
        pass_idx = max(1, int(job.get("pass_index") or 1))
        tier, samples = _cell_priority(
            cell,
            pol,
            is_challenger=_is_challenger_or_local_tag(job, discovery),
            pass_index=pass_idx,
        )
        if samples == 0:
            zero_targets.add(str(job.get("display_slot_id") or sid))
        weak_count += int(tier == _TIER_WEAK)
        undersampled_count += int(tier in {_TIER_ZERO_SAMPLE_CHALLENGER, _TIER_UNDERSAMPLED})
        job["targeting_tier"] = tier
        scored.append(((pass_idx, tier, samples, idx), job, tier))
    scored.sort(key=lambda item: item[0])
    selected, throttled, benched_items = filter_proven_jobs_atomic(
        scored, proven_tier=_TIER_PROVEN, maintenance_case_limit=pol.maintenance_case_limit
    )
    selected = enforce_pass1_local_fairness(
        selected,
        discovery=discovery,
        remaining_wall_clock_ms=remaining_wall_clock_ms,
        local_sample_counts=local_sample_counts,
        feedback=feedback,
        models_catalog=models_catalog,
    )
    return selected, {
        "mode": "coverage",
        "coverage_source": coverage.source,
        "proven_throttled_jobs": throttled,
        "benched_proven_items": len(benched_items),
        "zero_sample_targets": len(zero_targets),
        "prioritized_weak_cells": weak_count,
        "prioritized_undersampled_cells": undersampled_count,
        "catalogs_mutated": False,
    }


def apply_coverage_to_exploration(  # noqa: PLR0913
    explore_pools: Mapping[str, list[str]],
    base_slot_by_prov: Mapping[str, str],
    *,
    coverage: CoverageSnapshot | None,
    targeting_mode: str,
    established_slots: Sequence[str],
    slot_upstreams: Mapping[str, str],
    base_explore_cap: int,
    max_candidates: int,
) -> tuple[dict[str, list[str]], int]:
    """Reorder exploration pools least-sampled-first and shift proven capacity in coverage mode."""
    if targeting_mode != "coverage" or coverage is None or not coverage.has_history:
        return {p: list(v) for p, v in explore_pools.items()}, base_explore_cap
    ordered = prioritize_provider_pools(explore_pools, base_slot_by_prov, coverage)
    cap = coverage_adjusted_explore_cap(
        established_slots,
        slot_upstreams,
        coverage,
        base_explore_cap=base_explore_cap,
        max_candidates=max_candidates,
    )
    return ordered, cap


def format_targeting_and_vram_lines(
    report: Mapping[str, Any], by_slot: Mapping[str, Any]
) -> list[str]:
    """Render concise targeting and local VRAM cold/warm load lines for the scoreboard."""
    lines: list[str] = []
    targeting = report.get("targeting")
    if isinstance(targeting, Mapping) and str(targeting.get("mode") or "") == "coverage":
        lines.append(
            f"Targeting (coverage via {targeting.get('coverage_source', 'history')}): "
            f"zero_sample_targets={int(targeting.get('zero_sample_targets') or 0)}, "
            f"weak={int(targeting.get('prioritized_weak_cells') or 0)}, "
            f"under_sampled={int(targeting.get('prioritized_undersampled_cells') or 0)}, "
            f"benched_proven_items={int(targeting.get('benched_proven_items') or 0)}, "
            f"proven_throttled={int(targeting.get('proven_throttled_jobs') or 0)}"
        )
    parts: list[str] = []
    for slot_id, stats in sorted(by_slot.items()):
        if not isinstance(stats, Mapping):
            continue
        w_n = max(0, int(stats.get("warm_runs") or 0))
        c_n = max(0, int(stats.get("cold_load_runs") or 0))
        if w_n == 0 and c_n == 0:
            continue
        bits = [f"warm={stats.get('warm_p50_ms')}ms(n={w_n})" if w_n else "warm=n=0"]
        if c_n:
            bits.append(f"cold={stats.get('cold_load_p50_ms')}ms(n={c_n})")
        if (oh := stats.get("cold_load_overhead_ms")) is not None:
            bits.append(f"overhead=+{oh}ms")
        parts.append(f"{slot_id}[{', '.join(bits)}]")
    if parts:
        lines.append(f"Local VRAM load: {'; '.join(parts)}")
    return lines


def prepare_targeted_sweep_plan(  # noqa: PLR0913
    *,
    targeting: str | None,
    coverage_snapshot: CoverageSnapshot | None,
    analytics_db_path: Any,
    routing_feedback: Mapping[str, Any] | None,
    routing_feedback_path: Any,
    explicit_slots: Sequence[str],
    variant_specs: Sequence[tuple[str, str]],
) -> tuple[CoverageSnapshot, str, dict[Any, int] | None]:
    """Load read-only coverage, resolve targeting mode, and derive local tag counts."""
    coverage = (
        coverage_snapshot
        if isinstance(coverage_snapshot, CoverageSnapshot)
        else load_eval_coverage(
            analytics_db_path=analytics_db_path,
            routing_feedback=routing_feedback,
            routing_feedback_path=routing_feedback_path,
        )
    )
    mode = resolve_targeting_mode(
        targeting,
        has_history=coverage.has_history,
        explicit_slots=explicit_slots,
        variant_specs=variant_specs,
    )
    counts = (
        coverage.local_tag_sample_counts() if mode == "coverage" and coverage.has_history else None
    )
    return coverage, mode, counts


__all__ = [
    "VALID_TARGETING_MODES",
    "apply_coverage_targeting_to_jobs",
    "apply_coverage_to_exploration",
    "coverage_adjusted_explore_cap",
    "enforce_pass1_local_fairness",
    "format_targeting_and_vram_lines",
    "is_proven_strong",
    "prepare_targeted_sweep_plan",
    "prioritize_provider_pools",
    "resolve_targeting_mode",
]
