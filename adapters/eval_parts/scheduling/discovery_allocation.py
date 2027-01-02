"""Dynamic coverage-gap discovery share allocation for exploration sweeps."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

from adapters.eval_parts.execution.runtime_policy import (
    CoverageTargetingPolicy,
    load_coverage_targeting_policy,
)
from adapters.eval_parts.scheduling.coverage import CoverageSnapshot
from adapters.eval_parts.scheduling.explore_state import parse_capacity_split
from adapters.eval_parts.scheduling.targeting import (
    apply_coverage_to_exploration,
    prioritize_provider_pools,
)

AUTO_EXPLORE_SPLIT = "auto"

_MANUAL_PERCENT_BASE = 100.0

_SPLIT_PERCENT_TOTAL = 100


def is_auto_split_spec(raw: str | None) -> bool:
    """Return True when ``raw`` requests dynamic coverage-gap discovery allocation."""
    cleaned = str(raw or "").strip().lower()
    return not cleaned or cleaned == AUTO_EXPLORE_SPLIT


def _is_proven_established(
    slot_id: str,
    upstream: str | None,
    coverage: CoverageSnapshot | None,
    policy: CoverageTargetingPolicy,
) -> bool:
    if coverage is None or not coverage.has_history:
        return False
    cell = coverage.cell(slot_id, upstream, None, None)
    if cell is None:
        return False
    return (
        cell.samples >= policy.proven_min_samples
        and cell.pass_rate >= policy.proven_pass_rate_floor
        and not cell.needs_calibration
    )


def _discovered_sample_stats(
    explore_pools: Mapping[str, Sequence[str]],
    base_slot_by_prov: Mapping[str, str],
    coverage: CoverageSnapshot | None,
) -> tuple[int, int, list[int]]:
    total = 0
    zero_samples = 0
    samples: list[int] = []
    for prov, models in explore_pools.items():
        slot_id = base_slot_by_prov.get(prov, "")
        for mid in models:
            total += 1
            count = coverage.model_sample_count(slot_id, mid) if coverage is not None else 0
            samples.append(count)
            if count == 0:
                zero_samples += 1
    return total, zero_samples, samples


def compute_dynamic_discovery_allocation(  # noqa: PLR0913
    explore_pools: Mapping[str, Sequence[str]],
    recovery_pools: Mapping[str, Sequence[str]],
    base_slot_by_prov: Mapping[str, str],
    *,
    established_slots: Sequence[str],
    slot_upstreams: Mapping[str, str],
    coverage: CoverageSnapshot | None,
    max_candidates: int,
    established_count: int,
    policy: CoverageTargetingPolicy | None = None,
) -> dict[str, Any]:
    """Derive discovery share and candidate caps dynamically from empirical coverage gaps."""
    pol = policy or load_coverage_targeting_policy()
    cap = max(1, int(max_candidates))
    est_n = max(1, int(established_count))
    total_disc, zero_disc, disc_samples = _discovered_sample_stats(
        explore_pools, base_slot_by_prov, coverage
    )
    total_rec = sum(len(items) for items in recovery_pools.values())
    proven_est = sum(
        1
        for sid in established_slots
        if _is_proven_established(sid, slot_upstreams.get(sid), coverage, pol)
    )
    proven_ratio = proven_est / max(1, len(established_slots)) if established_slots else 0.0
    untested_ratio = (zero_disc / total_disc) if total_disc > 0 else 0.0

    if total_disc == 0:
        discovery_share = 0.0
        exp_cap = 0
    elif zero_disc > 0:
        gap_pressure = zero_disc / (zero_disc + est_n)
        raw_share = gap_pressure * (0.5 + 0.5 * untested_ratio) + 0.15 * proven_ratio
        discovery_share = round(min(0.95, max(0.2, raw_share)), 4)
        exp_cap = (
            min(cap, total_disc)
            if zero_disc >= cap
            else min(cap, total_disc, max(zero_disc, math.ceil(cap * discovery_share)))
        )
    else:
        avg_samples = sum(disc_samples) / len(disc_samples)
        taper = 1.0 / (1.0 + avg_samples)
        gap_pressure = total_disc / (total_disc + est_n)
        raw_share = gap_pressure * taper + 0.1 * proven_ratio
        discovery_share = round(max(0.05, min(0.5, raw_share)), 4)
        exp_cap = min(cap, total_disc, max(1, round(cap * discovery_share)))

    rec_cap = min(cap, total_rec, max(1, math.ceil(cap * 0.25))) if total_rec > 0 else 0
    return {
        "allocation_mode": "dynamic",
        "split_label": AUTO_EXPLORE_SPLIT,
        "established_cap": max(0, int(established_count)),
        "explore_cap": exp_cap,
        "recovery_cap": rec_cap,
        "discovery_share": discovery_share,
        "untested_discovered_ratio": round(untested_ratio, 4),
        "zero_sample_targets": zero_disc,
        "benched_proven_items": proven_est,
        "total_discovered_candidates": total_disc,
    }


def summarize_manual_allocation_telemetry(  # noqa: PLR0913
    explore_pools: Mapping[str, Sequence[str]],
    base_slot_by_prov: Mapping[str, str],
    *,
    established_slots: Sequence[str],
    slot_upstreams: Mapping[str, str],
    coverage: CoverageSnapshot | None,
    split: tuple[int, int, int],
    policy: CoverageTargetingPolicy | None = None,
) -> dict[str, Any]:
    """Attach consistent discovery telemetry when an explicit manual A/B/C split is used."""
    pol = policy or load_coverage_targeting_policy()
    total_disc, zero_disc, _samples = _discovered_sample_stats(
        explore_pools, base_slot_by_prov, coverage
    )
    proven_est = sum(
        1
        for sid in established_slots
        if _is_proven_established(sid, slot_upstreams.get(sid), coverage, pol)
    )
    return {
        "allocation_mode": "manual",
        "discovery_share": round(split[1] / _MANUAL_PERCENT_BASE, 4),
        "untested_discovered_ratio": round(zero_disc / total_disc, 4) if total_disc > 0 else 0.0,
        "zero_sample_targets": zero_disc,
        "benched_proven_items": proven_est,
        "total_discovered_candidates": total_disc,
    }


def compute_manual_capacity_caps(
    *,
    established_count: int,
    split: tuple[int, int, int],
    max_candidates: int,
    max_iterations: int | None,
) -> tuple[int, int, int]:
    """Compute established, explore, and recovery caps for an explicit manual A/B/C split."""
    est_pct, exp_pct, rec_pct = split
    cap = max(1, int(max_candidates))
    if max_iterations is not None and max_iterations > 0:
        est_cap = max(1, math.floor(max_iterations * est_pct / _SPLIT_PERCENT_TOTAL))
        exp_raw = math.floor(max_iterations * exp_pct / _SPLIT_PERCENT_TOTAL)
        rec_raw = math.floor(max_iterations * rec_pct / _SPLIT_PERCENT_TOTAL)
        exp_cap = min(cap, max(1 if exp_pct > 0 else 0, exp_raw))
        rec_cap = min(cap, max(1 if rec_pct > 0 else 0, rec_raw))
        return min(established_count, est_cap), exp_cap, rec_cap
    base_total = max(established_count, 1)
    exp_cap = min(cap, max(1 if exp_pct > 0 else 0, round(base_total * exp_pct / max(1, est_pct))))
    rec_cap = min(cap, max(1 if rec_pct > 0 else 0, round(base_total * rec_pct / max(1, est_pct))))
    return established_count, exp_cap, rec_cap


def resolve_exploration_allocation(  # noqa: PLR0913
    *,
    split_spec: str,
    explore_pools: Mapping[str, list[str]],
    recovery_pools: Mapping[str, list[str]],
    base_slot_by_prov: Mapping[str, str],
    established_slots: Sequence[str],
    slot_upstreams: Mapping[str, str],
    coverage: Any,
    targeting_mode: str,
    established_count: int,
    max_candidates: int,
    max_iterations: int | None,
) -> tuple[dict[str, list[str]], int, int, int, str, dict[str, Any]]:
    """Resolve dynamic coverage-gap caps (``auto``) or manual ``A/B/C`` override caps."""
    if is_auto_split_spec(split_spec):
        ordered_pools = prioritize_provider_pools(explore_pools, base_slot_by_prov, coverage)
        dyn = compute_dynamic_discovery_allocation(
            ordered_pools,
            recovery_pools,
            base_slot_by_prov,
            established_slots=established_slots,
            slot_upstreams=slot_upstreams,
            coverage=coverage,
            max_candidates=max_candidates,
            established_count=established_count,
        )
        return (
            ordered_pools,
            int(dyn["established_cap"]),
            int(dyn["explore_cap"]),
            int(dyn["recovery_cap"]),
            AUTO_EXPLORE_SPLIT,
            dyn,
        )
    split = parse_capacity_split(split_spec)
    est_cap, exp_cap, rec_cap = compute_manual_capacity_caps(
        established_count=established_count,
        split=split,
        max_candidates=max_candidates,
        max_iterations=max_iterations,
    )
    ordered_pools, exp_cap = apply_coverage_to_exploration(
        explore_pools,
        base_slot_by_prov,
        coverage=coverage,
        targeting_mode=targeting_mode,
        established_slots=established_slots,
        slot_upstreams=slot_upstreams,
        base_explore_cap=exp_cap,
        max_candidates=max_candidates,
    )
    meta = summarize_manual_allocation_telemetry(
        ordered_pools,
        base_slot_by_prov,
        established_slots=established_slots,
        slot_upstreams=slot_upstreams,
        coverage=coverage,
        split=split,
    )
    return ordered_pools, est_cap, exp_cap, rec_cap, f"{split[0]}/{split[1]}/{split[2]}", meta


__all__ = [
    "AUTO_EXPLORE_SPLIT",
    "compute_dynamic_discovery_allocation",
    "compute_manual_capacity_caps",
    "is_auto_split_spec",
    "resolve_exploration_allocation",
    "summarize_manual_allocation_telemetry",
]
