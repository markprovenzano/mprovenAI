"""Dynamic coverage-deficit ranking for 6D catalog eval case buckets."""

from __future__ import annotations

import statistics
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from adapters.model_check_parts.model_lineage import (
    canonical_provider_key,
    is_same_model_family,
)
from adapters.model_check_parts.reviewer_diversity import explicit_local_checker_fallback

from .coverage import CoverageSnapshot
from .runtime_policy import CoverageTargetingPolicy, load_coverage_targeting_policy


def opt_float(val: Any) -> float | None:
    """Return ``float(val)`` for non-bool numeric inputs, otherwise ``None``."""
    return float(val) if not isinstance(val, bool) and isinstance(val, int | float) else None


def feedback_cold_overhead_ms(
    slot_id: str, slot_map: Mapping[str, Mapping[str, Any]], fallback_ms: float
) -> float:
    """Return empirical cold-load overhead in ms for ``slot_id`` or median/fallback."""
    stats = slot_map.get(slot_id)
    if isinstance(stats, Mapping):
        if (oh := opt_float(stats.get("cold_load_overhead_ms"))) is not None and oh >= 0.0:
            return oh
        warm, cold = opt_float(stats.get("warm_p50_ms")), opt_float(stats.get("cold_load_p50_ms"))
        if warm is not None and cold is not None and cold >= warm:
            return cold - warm
    obs = [
        oh
        for row in slot_map.values()
        if isinstance(row, Mapping)
        and (oh := opt_float(row.get("cold_load_overhead_ms"))) is not None
        and oh > 0.0
    ]
    return float(statistics.median(obs)) if obs else max(0.0, fallback_ms)


_CASE_DIM_KEYS: dict[str, tuple[str, str]] = {
    "role": ("roles", "role_id"),
    "skill": ("skills", "skill_id"),
    "tool": ("tools", "tool_id"),
    "input_format": ("input_formats", "input_format_id"),
    "output_format": ("output_formats", "output_format_id"),
}


def case_dimension_and_id(case: Mapping[str, Any]) -> tuple[str, str]:
    """Return ``(dimension_name, item_id)`` for one role, skill, tool, or format case."""
    if pair := _CASE_DIM_KEYS.get(str(case.get("kind") or "").strip()):
        dim, field = pair
        if item_id := str(case.get(field) or "").strip():
            return dim, item_id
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


def _fallback_without_catalog(
    drafter_slot_id: str,
    pool: Sequence[str],
    offset: int,
    drafter_upstream: str | None,
    slot_upstreams: Mapping[str, str] | None,
) -> tuple[str, bool]:
    ups = slot_upstreams or {}
    d_up = drafter_upstream or ups.get(drafter_slot_id)
    valid = [
        cid
        for cid in pool
        if not (d_up and ups.get(cid) and is_same_model_family(d_up, ups.get(cid)))
    ]
    return (valid[offset % len(valid)], False) if valid else ("", False)


def _select_from_ranked(
    drafter_slot_id: str,
    ranked: Sequence[Mapping[str, Any]],
    models_by_id: Mapping[str, Mapping[str, Any]],
    slot_endpoints: Mapping[str, str] | None,
    offset: int,
) -> tuple[str, bool]:
    healthy = [r for r in ranked if not r["blocked"] and not r["same_lineage"]]
    if cross_prov := [r for r in healthy if r["distinct_provider"]]:
        return str(cross_prov[offset % len(cross_prov)]["slot_id"]), False
    if not (local_distinct := [r for r in healthy if r["is_local"]]):
        return "", False
    d_entry = models_by_id.get(drafter_slot_id, {"model_id": drafter_slot_id})
    d_ep = (slot_endpoints or {}).get(drafter_slot_id) or str(d_entry.get("endpoint_url") or "")
    d_prov = canonical_provider_key(
        str(d_entry.get("provider") or ""), slot_id=drafter_slot_id, endpoint_url=d_ep or None
    )
    return str(local_distinct[offset % len(local_distinct)]["slot_id"]), d_prov == "local_gpu"


def select_ready_diverse_checker(  # noqa: PLR0913
    drafter_slot_id: str,
    candidate_slot_ids: Sequence[str],
    models_by_id: Mapping[str, Mapping[str, Any]],
    *,
    offset: int = 0,
    drafter_upstream: str | None = None,
    slot_upstreams: Mapping[str, str] | None = None,
    slot_endpoints: Mapping[str, str] | None = None,
    loaded_local_models: Collection[str] | None = None,
    local_slot_ids: Collection[str] | None = None,
    excluded_slots: Collection[str] = (),
    feedback: Mapping[str, Any] | None = None,
    quota_state: Mapping[str, Any] | None = None,
) -> tuple[str, bool]:
    """Select one ready, non-quarantined, distinct-lineage checker or ``('', False)``."""
    from .checker_scoring import rank_checker_candidates  # noqa: PLC0415

    blocked = {drafter_slot_id, *{str(s).strip() for s in excluded_slots if str(s).strip()}}
    pool = [cid for cid in dict.fromkeys(candidate_slot_ids) if cid and cid not in blocked]
    if not pool:
        return "", False
    if not models_by_id:
        return _fallback_without_catalog(
            drafter_slot_id, pool, offset, drafter_upstream, slot_upstreams
        )
    ranked = rank_checker_candidates(
        drafter_slot_id,
        pool,
        models_by_id,
        drafter_upstream=drafter_upstream,
        slot_upstreams=slot_upstreams,
        slot_endpoints=slot_endpoints,
        loaded_local_models=loaded_local_models,
        local_slot_ids=local_slot_ids,
        feedback=feedback,
        quota_state=quota_state,
        require_distinct_provider=True,
        require_distinct_lineage=True,
    )
    return _select_from_ranked(drafter_slot_id, ranked, models_by_id, slot_endpoints, offset)


def _ordered_checker_pools(
    drafter_id: str, discovery: Mapping[str, Any], *, rotate: bool
) -> list[list[str]]:
    ready = [
        str(s) for s in discovery.get("all_ready_slots", []) if str(s) and str(s) != drafter_id
    ]
    if not ready:
        return []
    if rotate:
        ready_set = set(ready)
        selected = [str(s) for s in discovery.get("selected_slots", []) if str(s) in ready_set]
        if selected and len(selected) < len(ready):
            return [selected, ready]
    return [ready]


def _disc_kw(discovery: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "slot_upstreams": discovery.get("slot_upstream_models"),
        "slot_endpoints": discovery.get("resolved_local_endpoints"),
        "loaded_local_models": discovery.get("loaded_local_models"),
        "local_slot_ids": discovery.get("all_ready_local_slots") or discovery.get("local_slots"),
    }


def pick_sweep_checker(  # noqa: PLR0913
    drafter_id: str,
    *,
    drafter_upstream: str | None = None,
    explicit: str | None,
    discovery: Mapping[str, Any],
    offset: int,
    rotate: bool,
    models_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    feedback: Mapping[str, Any] | None = None,
    quota_state: Mapping[str, Any] | None = None,
) -> tuple[str, bool]:
    """Select one ready distinct-lineage checker slot for a scheduled sweep job."""
    if explicit and (clean := explicit.strip()):
        return clean, explicit_local_checker_fallback(
            drafter_id,
            clean,
            models_by_id,
            drafter_upstream=drafter_upstream,
            slot_upstreams=discovery.get("slot_upstream_models"),
            slot_endpoints=discovery.get("resolved_local_endpoints"),
        )
    dkw = _disc_kw(discovery)
    quar = discovery.get("quarantined_slots") or ()
    for pool in _ordered_checker_pools(drafter_id, discovery, rotate=rotate):
        picked, local_fb = select_ready_diverse_checker(
            drafter_id,
            pool,
            models_by_id or {},
            offset=offset,
            drafter_upstream=drafter_upstream,
            excluded_slots=quar,
            feedback=feedback,
            quota_state=quota_state,
            **dkw,
        )
        if picked:
            return picked, local_fb
    return "", False


def _replacement_checker_with_fallback(
    job: Mapping[str, Any],
    excluded: set[str],
    discovery: Mapping[str, Any],
    *,
    models_catalog: Any = None,
    feedback: Mapping[str, Any] | None = None,
) -> tuple[str, bool]:
    from .local_schedule import _catalog_index  # noqa: PLC0415

    if (current := str(job.get("checker_slot_id") or "").strip()) and current not in excluded:
        return current, bool(job.get("local_checker_fallback"))
    ready = discovery.get("all_ready_slots") or discovery.get("selected_slots")
    if not isinstance(ready, Sequence) or isinstance(ready, str | bytes):
        return "", False
    by_id = _catalog_index(models_catalog) if models_catalog is not None else {}
    return select_ready_diverse_checker(
        str(job["slot_id"]),
        [str(s) for s in ready if str(s).strip()],
        by_id,
        offset=max(0, int(job.get("pass_index") or 1) - 1),
        drafter_upstream=str(job.get("upstream_model_override") or "").strip() or None,
        excluded_slots={*excluded, *(discovery.get("quarantined_slots") or ())},
        feedback=feedback,
        **_disc_kw(discovery),
    )


def replacement_checker(
    job: Mapping[str, Any],
    excluded: set[str],
    discovery: Mapping[str, Any],
    *,
    models_catalog: Any = None,
    feedback: Mapping[str, Any] | None = None,
) -> str:
    """Return the scheduled checker, or the next ready distinct-lineage peer once excluded."""
    return _replacement_checker_with_fallback(
        job, excluded, discovery, models_catalog=models_catalog, feedback=feedback
    )[0]


def prepare_sweep_job(
    job: Mapping[str, Any], excluded: set[str], ctx: Mapping[str, Any]
) -> tuple[dict[str, Any], str, str]:
    """Resolve active job dict plus ``(slot_id, checker_id)``, honoring rotation and skips."""
    updated = dict(job)
    if ctx.get("rotate_checker"):
        picked, local_fb = _replacement_checker_with_fallback(
            updated,
            excluded,
            ctx.get("discovery") or {},
            models_catalog=ctx.get("models_catalog"),
            feedback=ctx.get("routing_feedback"),
        )
        updated["checker_slot_id"], updated["local_checker_fallback"] = picked, local_fb
    slot_id, checker_id = str(updated["slot_id"]), str(updated.get("checker_slot_id") or "").strip()
    if not checker_id and ctx.get("custom_gate_loop_runner"):
        ready = (ctx.get("discovery") or {}).get("all_ready_slots") or ()
        if not any(str(s).strip() and str(s).strip() != slot_id for s in ready):
            checker_id = slot_id
    return updated, slot_id, checker_id


__all__ = [
    "bucket_deficit_key",
    "case_dimension_and_id",
    "pick_sweep_checker",
    "prepare_sweep_job",
    "rank_catalog_cases_by_coverage",
    "rank_dimension_buckets",
    "replacement_checker",
    "select_ready_diverse_checker",
]
