"""Dynamic coverage-deficit ranking for 6D catalog eval case buckets."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .coverage import CoverageSnapshot
from .runtime_policy import CoverageTargetingPolicy, load_coverage_targeting_policy


def case_dimension_and_id(case: Mapping[str, Any]) -> tuple[str, str]:
    """Return ``(dimension_name, item_id)`` for one role, skill, tool, or format case."""
    kind = str(case.get("kind") or "").strip()
    if kind == "role" and (rid := str(case.get("role_id") or "").strip()):
        return "roles", rid
    if kind == "skill" and (sid := str(case.get("skill_id") or "").strip()):
        return "skills", sid
    if kind == "tool" and (tid := str(case.get("tool_id") or "").strip()):
        return "tools", tid
    if kind == "input_format" and (fid := str(case.get("input_format_id") or "").strip()):
        return "input_formats", fid
    if kind == "output_format" and (fid := str(case.get("output_format_id") or "").strip()):
        return "output_formats", fid
    return "other", str(case.get("case_id") or "").strip()


def rank_catalog_cases_by_coverage(
    cases: Sequence[Mapping[str, Any]],
    *,
    coverage: CoverageSnapshot | None,
    targeting_mode: str = "uniform",
    policy: CoverageTargetingPolicy | None = None,
) -> list[dict[str, Any]]:
    """Order dimension cases least-sampled-first in coverage mode, benching proven items."""
    items = [dict(c) for c in cases]
    if targeting_mode != "coverage" or coverage is None or not coverage.has_history:
        return items
    pol = policy or load_coverage_targeting_policy()
    scored: list[tuple[tuple[int, int, int, int], dict[str, Any]]] = []
    for idx, case in enumerate(items):
        dim, item_id = case_dimension_and_id(case)
        samples = coverage.dimension_sample_count(dim, item_id) if dim != "other" else 0
        weak = coverage.dimension_needs_calibration(dim, item_id, pol) if dim != "other" else False
        benched = int(samples >= pol.proven_min_samples and not weak)
        scored.append(((benched, samples, 0 if weak else 1, idx), case))
    scored.sort(key=lambda pair: pair[0])
    return [case for _key, case in scored]


def bucket_deficit_key(
    bucket: Sequence[Mapping[str, Any]],
    *,
    coverage: CoverageSnapshot | None,
    targeting_mode: str,
) -> tuple[int, float, float, str]:
    """Compute empirical coverage-deficit sort key with alphabetical dimension tie-break."""
    dim = case_dimension_and_id(bucket[0])[0] if bucket else "other"
    if targeting_mode != "coverage" or coverage is None or not coverage.has_history or not bucket:
        return (0, 0.0, 0.0, dim)
    counts = [
        coverage.dimension_sample_count(c_dim, item_id) if c_dim != "other" else 0
        for c_dim, item_id in (case_dimension_and_id(c) for c in bucket)
    ]
    zero_share = sum(1 for n in counts if n == 0) / float(len(counts))
    return (min(counts), -zero_share, sum(counts) / float(len(counts)), dim)


def rank_dimension_buckets(
    buckets: Sequence[Sequence[Mapping[str, Any]]],
    *,
    coverage: CoverageSnapshot | None,
    targeting_mode: str = "uniform",
) -> list[list[dict[str, Any]]]:
    """Order non-empty dimension buckets dynamically by empirical coverage deficit."""
    ranked = [
        rank_catalog_cases_by_coverage(group, coverage=coverage, targeting_mode=targeting_mode)
        for group in buckets
        if group
    ]
    ranked.sort(
        key=lambda grp: bucket_deficit_key(grp, coverage=coverage, targeting_mode=targeting_mode)
    )
    return ranked


__all__ = [
    "bucket_deficit_key",
    "case_dimension_and_id",
    "rank_catalog_cases_by_coverage",
    "rank_dimension_buckets",
]
