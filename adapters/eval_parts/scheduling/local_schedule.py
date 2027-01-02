"""Local tag discovery, model-grouped batching, cold-load tagging, and pass-1 budget slicing."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.contract_parts.lineage import is_model_loaded_in_vram, match_local_model_tag
from adapters.eval_parts.execution.modality import is_chat_capable_model
from adapters.eval_parts.execution.runtime_policy import (
    EvalRuntimePolicy,
    load_eval_runtime_policy,
)
from adapters.eval_parts.faults.infra_faults import find_catalog_slot_entry
from adapters.onboarding_parts.local_vram import (
    deduplicate_local_slots as _deduplicate_local_slots_core,
)
from adapters.onboarding_parts.local_vram import probe_loaded_local_models
from adapters.onboarding_parts.local_vram import (
    resolve_live_local_load_state as _resolve_live_local_load_state,
)


def _catalog_index(
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]]:
    raw = (
        models_catalog.get("models", []) if isinstance(models_catalog, Mapping) else models_catalog
    )
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return {}
    return {
        str(entry["model_id"]).strip(): entry
        for entry in raw
        if isinstance(entry, Mapping) and str(entry.get("model_id") or "").strip()
    }


def deduplicate_local_slots(
    local_slots: Sequence[str],
    *,
    resolved_endpoints: Mapping[str, str],
    resolved_models: Mapping[str, str],
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    preferred_slot_id: str | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Deduplicate local slots resolving to identical ``(endpoint_url, upstream_model)`` pairs."""
    return _deduplicate_local_slots_core(
        local_slots,
        resolved_endpoints=resolved_endpoints,
        resolved_models=resolved_models,
        by_id=_catalog_index(models_catalog),
        preferred_slot_id=preferred_slot_id,
    )


def discovered_local_pairs(discovery: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Extract normalized ``(slot_id, upstream_model)`` pairs for ``--scope local``."""
    if str(discovery.get("scope") or "").strip().lower() != "local":
        return []
    raw = discovery.get("discovered_local_variants")
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    pairs: list[tuple[str, str]] = []
    for item in raw:
        if isinstance(item, Mapping):
            sid = str(item.get("slot_id") or "").strip()
            up = str(item.get("upstream_model") or "").strip()
            if sid and up:
                pairs.append((sid, up))
    return pairs


def _covered_local_tags(
    selected_local: Sequence[str],
    resolved_local: Mapping[str, str],
    slot_upstreams: Mapping[str, str],
) -> list[str]:
    covered: list[str] = []
    for sid in selected_local:
        tag = str(resolved_local.get(sid) or slot_upstreams.get(sid) or "").strip()
        if tag and tag not in covered:
            covered.append(tag)
    return covered


def _tags_from_runtime(
    rt: Any, selected_set: set[str], fallback_slot: str
) -> list[tuple[str, str]]:
    if not isinstance(rt, Mapping) or not rt.get("reachable"):
        return []
    rt_slots = [str(s).strip() for s in (rt.get("slot_ids") or ()) if str(s).strip()]
    anchor = next((s for s in rt_slots if s in selected_set), fallback_slot)
    return [
        (anchor, tag) for raw in (rt.get("installed_models") or ()) if (tag := str(raw).strip())
    ]


def _runtime_tag_pairs(
    doctor: Mapping[str, Any], selected_local: Sequence[str]
) -> list[tuple[str, str]]:
    selected_set = set(selected_local)
    fallback_slot = selected_local[0]
    pairs: list[tuple[str, str]] = []
    runtimes = doctor.get("local_runtimes")
    if isinstance(runtimes, Sequence) and not isinstance(runtimes, str | bytes):
        for rt in runtimes:
            pairs.extend(_tags_from_runtime(rt, selected_set, fallback_slot))
    if pairs:
        return pairs
    discovered = doctor.get("discovered_local_models")
    if isinstance(discovered, Sequence) and not isinstance(discovered, str | bytes):
        return [(fallback_slot, str(t).strip()) for t in discovered if str(t).strip()]
    return []


def discover_local_tag_variants(
    doctor: Mapping[str, Any],
    selected_local: Sequence[str],
    *,
    resolved_local: Mapping[str, str],
    slot_upstreams: Mapping[str, str],
    catalogs_dir: Path | None = None,
) -> list[tuple[str, str]]:
    """Return uncovered chat-capable ``(slot_id, tag)`` variants from reachable local runtimes."""
    if not selected_local:
        return []
    covered = _covered_local_tags(selected_local, resolved_local, slot_upstreams)
    variants: list[tuple[str, str]] = []
    seen_tags = list(covered)
    for slot_id, tag in _runtime_tag_pairs(doctor, selected_local):
        if match_local_model_tag(tag, seen_tags) is not None:
            continue
        if not is_chat_capable_model(tag, catalogs_dir=catalogs_dir):
            continue
        seen_tags.append(tag)
        variants.append((slot_id, tag))
    return variants


def append_discovered_local_variants(
    all_variants: list[tuple[str, str]],
    discovery: Mapping[str, Any],
    *,
    scope: str,
    variant_specs: Sequence[tuple[str, str]],
    explicit_slots: Sequence[str],
) -> bool:
    """Append discovered local tags for ``--scope local`` and report if base slots stay."""
    added = False
    if scope.strip().lower() != "local" or variant_specs or explicit_slots:
        return added
    for item in discovery.get("discovered_local_variants") or ():
        if not isinstance(item, Mapping):
            continue
        pair = (
            str(item.get("slot_id") or "").strip(),
            str(item.get("upstream_model") or "").strip(),
        )
        if pair[0] and pair[1] and pair not in all_variants:
            all_variants.append(pair)
            added = True
    return added


def _local_job_model_key(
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


def mark_local_cold_load_jobs(
    local_jobs: Sequence[dict[str, Any]],
    *,
    local_slots: set[str],
    resolved_local: Mapping[str, str] | None = None,
    slot_upstreams: Mapping[str, str] | None = None,
    preloaded_models: Collection[str] | None = None,
) -> list[dict[str, Any]]:
    """Tag local drafter jobs as ``cold_load`` or ``preloaded_warm``; leave cloud drafters unset."""
    resolved, upstreams = resolved_local or {}, slot_upstreams or {}
    active_key: tuple[str, str] | None = None
    tagged: list[dict[str, Any]] = []
    for raw in local_jobs:
        job = dict(raw)
        key = _local_job_model_key(
            job, local_slots=local_slots, resolved=resolved, upstreams=upstreams
        )
        drafter_is_local = str(job.get("slot_id") or "").strip() in local_slots
        if key is None:
            job["local_cold_load"] = False
            job["local_load_state"] = None
        else:
            norm = (key[0], key[1].lower())
            if drafter_is_local:
                if active_key is None and preloaded_models is not None:
                    is_cold = not bool(is_model_loaded_in_vram(key[1], preloaded_models))
                else:
                    is_cold = norm != active_key
                job["local_cold_load"] = is_cold
                job["local_load_state"] = "cold_load" if is_cold else "preloaded_warm"
            else:
                job["local_cold_load"] = False
                job["local_load_state"] = None
            active_key = norm
        tagged.append(job)
    return tagged


def resolve_live_local_load_state(
    active: dict[str, Any],
    slot_id: str,
    d_ovr: Mapping[str, Any] | None,
    ctx: Mapping[str, Any],
) -> None:
    """Refresh ``local_load_state`` via live ``/api/ps`` before executing a local drafter job."""
    entry = find_catalog_slot_entry(ctx.get("models_catalog"), slot_id)
    _resolve_live_local_load_state(active, slot_id, d_ovr, ctx, slot_entry=entry)


def _bucket_sample_count(
    local_sid: str,
    upstream: str,
    sample_counts: Mapping[Any, int] | None,
) -> int:
    if not isinstance(sample_counts, Mapping):
        return 0
    up_l = upstream.strip().lower()
    for key in ((local_sid, up_l), (local_sid, upstream), up_l, upstream):
        if key in sample_counts:
            return max(0, int(sample_counts[key]))
    return 0


def _flatten_local_buckets(
    local_buckets: Mapping[tuple[int, str, str], list[dict[str, Any]]],
    chunk: int | None,
    sample_counts: Mapping[Any, int] | None = None,
) -> list[dict[str, Any]]:
    def _sort_key(bkey: tuple[int, str, str]) -> tuple[int, int, str, str]:
        return (
            bkey[0],
            _bucket_sample_count(bkey[1], bkey[2], sample_counts),
            bkey[1],
            bkey[2],
        )

    if chunk is None:
        return [
            item for bkey in sorted(local_buckets, key=_sort_key) for item in local_buckets[bkey]
        ]
    chunked: dict[tuple[int, int, int, str, str], list[dict[str, Any]]] = {}
    for (pass_idx, local_sid, up), items in local_buckets.items():
        cnt = _bucket_sample_count(local_sid, up, sample_counts)
        for offset in range(0, len(items), chunk):
            chunked[(pass_idx, offset // chunk, cnt, local_sid, up)] = items[
                offset : offset + chunk
            ]
    return [item for ckey in sorted(chunked) for item in chunked[ckey]]


def group_local_jobs_by_model(  # noqa: PLR0913
    jobs: Sequence[Mapping[str, Any]],
    *,
    local_slots: set[str],
    resolved_local: Mapping[str, str] | None = None,
    slot_upstreams: Mapping[str, str] | None = None,
    batch_size: int | None = None,
    preloaded_models: Collection[str] | None = None,
    sample_counts: Mapping[Any, int] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition jobs into concurrent cloud jobs and least-sampled/model-grouped local batches."""
    resolved, upstreams = resolved_local or {}, slot_upstreams or {}
    chunk = max(1, int(batch_size)) if batch_size is not None else None
    cloud_jobs: list[dict[str, Any]] = []
    local_buckets: dict[tuple[int, str, str], list[dict[str, Any]]] = {}
    for raw in jobs:
        job = dict(raw)
        key = _local_job_model_key(
            job, local_slots=local_slots, resolved=resolved, upstreams=upstreams
        )
        if key is not None:
            pass_idx = max(1, int(job.get("pass_index") or 1))
            local_buckets.setdefault((pass_idx, key[0], key[1]), []).append(job)
        else:
            cloud_jobs.append(job)
    grouped_local = _flatten_local_buckets(local_buckets, chunk, sample_counts=sample_counts)
    tagged_local = mark_local_cold_load_jobs(
        grouped_local,
        local_slots=local_slots,
        resolved_local=resolved,
        slot_upstreams=upstreams,
        preloaded_models=preloaded_models,
    )
    return cloud_jobs, tagged_local


def clean_slots(raw: Any) -> list[str]:
    """Return deduplicated trimmed non-blank slot IDs from ``raw``."""
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return list(dict.fromkeys(str(item).strip() for item in raw if str(item).strip()))


def resolved_backends(doctor: Mapping[str, Any]) -> dict[str, str]:
    """Extract per-slot resolved secret backend mapping from ``run_runtime_doctor``."""
    diags = doctor.get("slot_diagnostics")
    if not isinstance(diags, Sequence) or isinstance(diags, str | bytes):
        return {}
    return {
        str(d["model_id"]).strip(): str(d["resolved_secret_backend"]).strip()
        for d in diags
        if isinstance(d, Mapping)
        and str(d.get("model_id") or "").strip()
        and str(d.get("resolved_secret_backend") or "").strip()
    }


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
    policy: EvalRuntimePolicy,
) -> tuple[float, float]:
    """Return ``(warm_p50_ms, cold_load_overhead_ms)`` from feedback or conservative priors."""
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
        p95_ms = (
            float(p95)
            if isinstance(p95, int | float) and not isinstance(p95, bool) and p95 > 0
            else 0.0
        )
        warm = max(p95_ms, float(policy.local_untested_case_estimate_ms))
    cold = row.get("cold_load_overhead_ms")
    if not isinstance(cold, int | float) or isinstance(cold, bool) or cold < 0:
        c_p50 = row.get("cold_load_p50_ms")
        cold = (
            max(0.0, float(c_p50) - float(warm))
            if isinstance(c_p50, int | float) and not isinstance(c_p50, bool)
            else float(policy.local_cold_load_swap_fallback_ms)
        )
    return max(250.0, float(warm)), max(0.0, float(cold))


def _canary_base_id(job: Mapping[str, Any]) -> str | None:
    case = job.get("case")
    if isinstance(case, Mapping) and case.get("kind") == "reviewer_canary":
        base_id = str(case.get("canary_base_id") or "").strip()
        if base_id:
            return base_id
    return None


def _group_atomic_units(items: Sequence[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group paired reviewer canaries sharing ``canary_base_id`` into indivisible atomic units."""
    units: list[list[dict[str, Any]]] = []
    canary_unit_idx: dict[str, int] = {}
    for item in items:
        base_id = _canary_base_id(item)
        if base_id is not None:
            if base_id in canary_unit_idx:
                units[canary_unit_idx[base_id]].append(item)
            else:
                canary_unit_idx[base_id] = len(units)
                units.append([item])
        else:
            units.append([item])
    return units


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


def _select_atomic_units_within_budget(
    units: Sequence[list[dict[str, Any]]],
    *,
    warm_ms: float,
    extra_ms: float,
    max_units: int | None,
) -> list[dict[str, Any]]:
    """Take the guaranteed first atomic unit plus extra whole units within budget and fair cap."""
    if not units:
        return []
    picked = list(units[0])
    used_units = 1
    remaining = max(0.0, extra_ms)
    for unit in units[1:]:
        if max_units is not None and used_units >= max_units:
            break
        unit_cost = warm_ms * len(unit)
        if unit_cost > remaining:
            break
        picked.extend(unit)
        remaining -= unit_cost
        used_units += 1
    return picked


def _allocate_group_slices(  # noqa: PLR0913
    pass1_groups: Sequence[tuple[tuple[str, str], list[dict[str, Any]]]],
    *,
    remaining_wall_clock_ms: float,
    preloaded_models: Collection[str] | None,
    feedback: Mapping[str, Any] | None,
    models_catalog: Any,
    policy: EvalRuntimePolicy | None = None,
) -> tuple[list[dict[str, Any]], float]:
    pol = policy or load_eval_runtime_policy()
    group_meta: list[tuple[list[list[dict[str, Any]]], float]] = []
    reserved_ms = 0.0
    for idx, ((sid, up), items) in enumerate(pass1_groups):
        units = _group_atomic_units(items)
        warm_ms, cold_ms = _estimate_target_ms(
            sid, up, feedback=feedback, models_catalog=models_catalog, policy=pol
        )
        eff_cold = 0.0 if (idx == 0 and is_model_loaded_in_vram(up, preloaded_models)) else cold_ms
        min_jobs = len(units[0]) if units else 0
        reserved_ms += eff_cold + warm_ms * min_jobs
        group_meta.append((units, warm_ms))
    surplus_ms = max(0.0, float(remaining_wall_clock_ms) - reserved_ms)
    per_target_extra_ms = surplus_ms / max(1, len(pass1_groups))
    fair_unit_cap = pol.local_pass1_fair_unit_cap if len(pass1_groups) > 1 else None
    allocated: list[dict[str, Any]] = []
    for units, warm_ms in group_meta:
        allocated.extend(
            _select_atomic_units_within_budget(
                units, warm_ms=warm_ms, extra_ms=per_target_extra_ms, max_units=fair_unit_cap
            )
        )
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
    policy: EvalRuntimePolicy | None = None,
) -> list[dict[str, Any]]:
    """Dynamically allocate pass-1 local cases evenly across waiting tags with atomic canaries."""
    if remaining_wall_clock_ms is None or remaining_wall_clock_ms <= 0 or not local_jobs:
        return [dict(j) for j in local_jobs]
    resolved, upstreams = resolved_local or {}, slot_upstreams or {}
    pass1_groups, later_jobs = _group_pass1_local_jobs(
        local_jobs, local_slots=local_slots, resolved=resolved, upstreams=upstreams
    )
    if not pass1_groups:
        return [dict(j) for j in local_jobs]
    allocated, _surplus_ms = _allocate_group_slices(
        pass1_groups,
        remaining_wall_clock_ms=remaining_wall_clock_ms,
        preloaded_models=preloaded_models,
        feedback=feedback,
        models_catalog=models_catalog,
        policy=policy,
    )
    if later_jobs:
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

    return mark_local_cold_load_jobs(
        allocated,
        local_slots=local_slots,
        resolved_local=resolved,
        slot_upstreams=upstreams,
        preloaded_models=preloaded_models,
    )


def enforce_pass1_local_fairness(  # noqa: PLR0913
    jobs: Sequence[Mapping[str, Any]],
    *,
    discovery: Mapping[str, Any],
    remaining_wall_clock_ms: float | None,
    local_sample_counts: Mapping[Any, int] | None = None,
    feedback: Mapping[str, Any] | None = None,
    models_catalog: Any = None,
) -> list[dict[str, Any]]:
    """Re-apply contiguous pass-1 local budget slicing after coverage targeting."""
    local_slots = {str(s) for s in (discovery.get("all_ready_local_slots") or ())}
    if not local_slots or remaining_wall_clock_ms is None or remaining_wall_clock_ms <= 0:
        return [dict(j) for j in jobs]

    cloud_jobs, local_jobs = group_local_jobs_by_model(
        jobs,
        local_slots=local_slots,
        resolved_local=discovery.get("resolved_local_models"),
        slot_upstreams=discovery.get("slot_upstream_models"),
        preloaded_models=discovery.get("loaded_local_models"),
        sample_counts=local_sample_counts,
    )
    sliced_local = partition_local_wall_clock_budget(
        local_jobs,
        remaining_wall_clock_ms=remaining_wall_clock_ms,
        local_slots=local_slots,
        resolved_local=discovery.get("resolved_local_models"),
        slot_upstreams=discovery.get("slot_upstream_models"),
        preloaded_models=discovery.get("loaded_local_models"),
        feedback=feedback,
        models_catalog=models_catalog,
    )
    return [*cloud_jobs, *sliced_local]


def _canary_pair_key(
    job: Mapping[str, Any], pass_idx: int, display: str
) -> tuple[int, str, str] | None:
    base = _canary_base_id(job)
    return (pass_idx, display, base) if base else None


def filter_proven_jobs_atomic(
    scored: Sequence[tuple[tuple[int, int, int, int], dict[str, Any], int]],
    *,
    proven_tier: int,
    maintenance_case_limit: int,
) -> tuple[list[dict[str, Any]], int, set[str]]:
    """Throttle proven strong jobs while keeping paired reviewer canaries atomic."""
    selected: list[dict[str, Any]] = []
    proven_kept: dict[tuple[int, str], int] = {}
    kept_canary_pairs: set[tuple[int, str, str]] = set()
    benched_items: set[str] = set()
    throttled = 0
    for _key, job, tier in scored:
        if tier != proven_tier:
            selected.append(job)
            continue
        pass_idx = max(1, int(job.get("pass_index") or 1))
        display = str(job.get("display_slot_id") or job.get("slot_id") or "")
        pair_key = _canary_pair_key(job, pass_idx, display)
        if pair_key is not None and pair_key in kept_canary_pairs:
            selected.append(job)
            continue
        pkey = (pass_idx, display)
        if proven_kept.get(pkey, 0) >= maintenance_case_limit:
            throttled += 1
            benched_items.add(display)
            continue
        proven_kept[pkey] = proven_kept.get(pkey, 0) + 1
        if pair_key is not None:
            kept_canary_pairs.add(pair_key)
        selected.append(job)
    return selected, throttled, benched_items


__all__ = [
    "append_discovered_local_variants",
    "clean_slots",
    "deduplicate_local_slots",
    "discover_local_tag_variants",
    "discovered_local_pairs",
    "enforce_pass1_local_fairness",
    "filter_proven_jobs_atomic",
    "group_local_jobs_by_model",
    "is_model_loaded_in_vram",
    "mark_local_cold_load_jobs",
    "partition_local_wall_clock_budget",
    "probe_loaded_local_models",
    "resolve_live_local_load_state",
    "resolved_backends",
]
