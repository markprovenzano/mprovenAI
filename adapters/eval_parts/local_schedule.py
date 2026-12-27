"""Local-scope tag discovery, model-grouped batching, and cold-load tagging."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.onboarding_parts.local_vram import (
    deduplicate_local_slots as _deduplicate_local_slots_core,
)
from adapters.onboarding_parts.local_vram import (
    is_model_loaded_in_vram,
    probe_loaded_local_models,
)
from adapters.onboarding_parts.local_vram import (
    resolve_live_local_load_state as _resolve_live_local_load_state,
)
from adapters.onboarding_parts.slots import match_local_model_tag

from .infra_faults import find_catalog_slot_entry
from .local_budget_slice import partition_local_wall_clock_budget
from .modality import is_chat_capable_model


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
    preferred_slot_id: str = "local_gpu_default",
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


__all__ = [
    "append_discovered_local_variants",
    "clean_slots",
    "deduplicate_local_slots",
    "discover_local_tag_variants",
    "discovered_local_pairs",
    "group_local_jobs_by_model",
    "is_model_loaded_in_vram",
    "mark_local_cold_load_jobs",
    "partition_local_wall_clock_budget",
    "probe_loaded_local_models",
    "resolve_live_local_load_state",
    "resolved_backends",
]
