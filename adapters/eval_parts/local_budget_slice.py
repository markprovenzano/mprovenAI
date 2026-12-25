"""Dynamic wall-clock budget partitioning for contiguous local model eval batches."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from adapters.onboarding_parts.local_vram import is_model_loaded_in_vram

from .infra_faults import find_catalog_slot_entry
from .runtime_policy import load_eval_runtime_policy


def _local_target_key(
    job: Mapping[str, Any],
    *,
    local_slots: set[str],
    resolved: Mapping[str, str],
    upstreams: Mapping[str, str],
) -> tuple[str, str] | None:
    sid, cid = str(job.get("slot_id") or ""), str(job.get("checker_slot_id") or "")
    case = job.get("case")
    is_canary = isinstance(case, Mapping) and case.get("kind") == "reviewer_canary"
    if sid not in local_slots and (is_canary or cid not in local_slots):
        return None
    local_sid = sid if sid in local_slots else cid
    ovr = str(job.get("upstream_model_override") or "").strip() if local_sid == sid else ""
    up = ovr or str(resolved.get(local_sid) or upstreams.get(local_sid) or "").strip()
    return local_sid, up


def _estimate_target_ms(
    slot_id: str,
    upstream: str,
    *,
    feedback: Mapping[str, Any] | None,
    models_catalog: Any,
    fallback_swap_ms: float,
) -> tuple[float, float]:
    """Return ``(warm_p50_ms, cold_load_overhead_ms)`` from feedback or catalog priors."""
    outcomes = feedback.get("slot_outcomes") if isinstance(feedback, Mapping) else None
    row: Mapping[str, Any] = {}
    if isinstance(outcomes, Mapping):
        for key in (f"{slot_id}[{upstream}]", slot_id):
            if isinstance(outcomes.get(key), Mapping):
                row = outcomes[key]
                break
    warm = row.get("warm_p50_ms") or row.get("median_latency_ms")
    if not isinstance(warm, int | float) or isinstance(warm, bool) or warm <= 0:
        entry = find_catalog_slot_entry(models_catalog, slot_id)
        p95 = entry.get("latency_p95_ms") if isinstance(entry, Mapping) else None
        warm = (
            float(p95)
            if isinstance(p95, int | float) and not isinstance(p95, bool) and p95 > 0
            else 2000.0
        )
    cold = row.get("cold_load_overhead_ms")
    if not isinstance(cold, int | float) or isinstance(cold, bool) or cold < 0:
        c_p50 = row.get("cold_load_p50_ms")
        cold = (
            max(0.0, float(c_p50) - float(warm))
            if isinstance(c_p50, int | float) and not isinstance(c_p50, bool)
            else fallback_swap_ms
        )
    return max(250.0, float(warm)), max(0.0, float(cold))


_PAIR_UNIT_SIZE = 2


def _min_contiguous_unit(items: Sequence[Mapping[str, Any]]) -> int:
    if len(items) < _PAIR_UNIT_SIZE:
        return len(items)
    c0, c1 = items[0].get("case"), items[1].get("case")
    if (
        isinstance(c0, Mapping)
        and isinstance(c1, Mapping)
        and c0.get("kind") == "reviewer_canary"
        and c1.get("kind") == "reviewer_canary"
        and c0.get("canary_base_id")
        and c0.get("canary_base_id") == c1.get("canary_base_id")
    ):
        return _PAIR_UNIT_SIZE
    return 1


def _group_pass1_local_jobs(
    local_jobs: Sequence[dict[str, Any]],
    *,
    local_slots: set[str],
    resolved: Mapping[str, str],
    upstreams: Mapping[str, str],
) -> tuple[list[tuple[tuple[str, str], list[dict[str, Any]]]], list[dict[str, Any]]]:
    pass1_groups: list[tuple[tuple[str, str], list[dict[str, Any]]]] = []
    later_jobs: list[dict[str, Any]] = []
    index_by_key: dict[tuple[str, str], int] = {}
    for job in local_jobs:
        pass_idx = max(1, int(job.get("pass_index") or 1))
        key = _local_target_key(
            job, local_slots=local_slots, resolved=resolved, upstreams=upstreams
        )
        if pass_idx > 1 or key is None:
            later_jobs.append(dict(job))
            continue
        if key not in index_by_key:
            index_by_key[key] = len(pass1_groups)
            pass1_groups.append((key, []))
        pass1_groups[index_by_key[key]][1].append(dict(job))
    return pass1_groups, later_jobs


def _allocate_group_slices(
    pass1_groups: Sequence[tuple[tuple[str, str], list[dict[str, Any]]]],
    *,
    remaining_wall_clock_ms: float,
    preloaded_models: Collection[str] | None,
    feedback: Mapping[str, Any] | None,
    models_catalog: Any,
) -> tuple[list[dict[str, Any]], float]:
    fallback_swap = float(load_eval_runtime_policy().local_cold_load_swap_fallback_ms)
    estimates: list[tuple[float, int]] = []
    reserved_ms = 0.0
    for idx, ((sid, up), items) in enumerate(pass1_groups):
        warm_ms, cold_ms = _estimate_target_ms(
            sid,
            up,
            feedback=feedback,
            models_catalog=models_catalog,
            fallback_swap_ms=fallback_swap,
        )
        eff_cold = 0.0 if (idx == 0 and is_model_loaded_in_vram(up, preloaded_models)) else cold_ms
        min_u = _min_contiguous_unit(items)
        reserved_ms += eff_cold + warm_ms * min_u
        estimates.append((warm_ms, min_u))
    surplus_ms = max(0.0, float(remaining_wall_clock_ms) - reserved_ms)
    per_target_extra_ms = surplus_ms / max(1, len(pass1_groups))
    allocated: list[dict[str, Any]] = []
    for (_key, items), (warm_ms, min_u) in zip(pass1_groups, estimates, strict=True):
        extra = int(per_target_extra_ms // warm_ms) if per_target_extra_ms > 0.0 else 0
        allocated.extend(items[: min(len(items), max(min_u, min_u + extra))])
    return allocated, surplus_ms


def partition_local_wall_clock_budget(  # noqa: PLR0913
    local_jobs: Sequence[dict[str, Any]],
    *,
    remaining_wall_clock_ms: float | None,
    local_slots: set[str],
    resolved_local: Mapping[str, str] | None = None,
    slot_upstreams: Mapping[str, str] | None = None,
    preloaded_models: Collection[str] | None = None,
    feedback: Mapping[str, Any] | None = None,
    models_catalog: Any = None,
    tag_cold_loads_fn: Any = None,
) -> list[dict[str, Any]]:
    """Dynamically allocate pass-1 local cases from wall-clock budget and warm/cold latency."""
    if remaining_wall_clock_ms is None or remaining_wall_clock_ms <= 0 or not local_jobs:
        return [dict(j) for j in local_jobs]
    resolved, upstreams = resolved_local or {}, slot_upstreams or {}
    pass1_groups, later_jobs = _group_pass1_local_jobs(
        local_jobs, local_slots=local_slots, resolved=resolved, upstreams=upstreams
    )
    if not pass1_groups:
        return [dict(j) for j in local_jobs]
    allocated, surplus_ms = _allocate_group_slices(
        pass1_groups,
        remaining_wall_clock_ms=remaining_wall_clock_ms,
        preloaded_models=preloaded_models,
        feedback=feedback,
        models_catalog=models_catalog,
    )
    if surplus_ms > 0.0 and later_jobs:
        allocated.extend(later_jobs)
    if callable(tag_cold_loads_fn):
        return list(
            tag_cold_loads_fn(
                allocated,
                local_slots=local_slots,
                resolved_local=resolved,
                slot_upstreams=upstreams,
                preloaded_models=preloaded_models,
            )
        )
    from .local_schedule import mark_local_cold_load_jobs  # noqa: PLC0415

    return mark_local_cold_load_jobs(
        allocated,
        local_slots=local_slots,
        resolved_local=resolved,
        slot_upstreams=upstreams,
        preloaded_models=preloaded_models,
    )


__all__ = ["partition_local_wall_clock_budget"]
