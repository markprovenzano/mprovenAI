"""Local-scope tag discovery, model-grouped batching, and cold-load tagging."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib import parse as urllib_parse

from adapters.onboarding_parts.slots import match_local_model_tag, normalize_host_endpoint

from .modality import is_chat_capable_model


def _canonical_local_endpoint(raw: Any) -> str:
    """Normalize local loopback endpoints so ``localhost`` and ``127.0.0.1`` match identically."""
    norm = normalize_host_endpoint(str(raw)) if isinstance(raw, str) and raw.strip() else None
    if not norm:
        return ""
    parsed = urllib_parse.urlsplit(norm)
    host = "localhost" if (parsed.hostname or "").lower() == "127.0.0.1" else parsed.hostname or ""
    netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    return urllib_parse.urlunsplit((parsed.scheme.lower(), netloc, parsed.path.rstrip("/"), "", ""))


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
    by_id = _catalog_index(models_catalog)
    groups: dict[tuple[str, str], list[str]] = {}
    raw_meta: dict[str, tuple[str, str]] = {}
    for sid in local_slots:
        entry = by_id.get(sid, {})
        ep = str(resolved_endpoints.get(sid) or entry.get("endpoint_url") or "").strip()
        mod = str(resolved_models.get(sid) or entry.get("upstream_model") or "").strip()
        raw_meta[sid] = (ep, mod)
        norm_ep = _canonical_local_endpoint(ep)
        key = (norm_ep, mod.lower()) if norm_ep else (f"__slot__:{sid}", "")
        groups.setdefault(key, []).append(sid)
    kept_set: set[str] = set()
    skipped: list[dict[str, Any]] = []
    for members in groups.values():
        keeper = preferred_slot_id if preferred_slot_id in members else members[0]
        kept_set.add(keeper)
        for sid in members:
            if sid != keeper:
                ep, mod = raw_meta[sid]
                skipped.append(
                    {
                        "slot_id": sid,
                        "kept_slot_id": keeper,
                        "endpoint_url": ep,
                        "upstream_model": mod or None,
                        "reason": "duplicate_local_endpoint_model",
                    }
                )
    return [sid for sid in local_slots if sid in kept_set], skipped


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


LOCAL_ROUND_ROBIN_BATCH_SIZE = 4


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
) -> list[dict[str, Any]]:
    """Tag the first job after every local model-tag transition with ``local_cold_load``."""
    resolved, upstreams = resolved_local or {}, slot_upstreams or {}
    active_key: tuple[str, str] | None = None
    tagged: list[dict[str, Any]] = []
    for raw in local_jobs:
        job = dict(raw)
        key = _local_job_model_key(
            job, local_slots=local_slots, resolved=resolved, upstreams=upstreams
        )
        norm = (key[0], key[1].lower()) if key is not None else None
        is_cold = norm is not None and norm != active_key
        job["local_cold_load"] = is_cold
        if norm is not None:
            active_key = norm
        tagged.append(job)
    return tagged


def _flatten_local_buckets(
    local_buckets: Mapping[tuple[int, str, str], list[dict[str, Any]]],
    chunk: int | None,
) -> list[dict[str, Any]]:
    if chunk is None:
        return [item for bkey in sorted(local_buckets) for item in local_buckets[bkey]]
    chunked: dict[tuple[int, int, str, str], list[dict[str, Any]]] = {}
    for (pass_idx, local_sid, up), items in local_buckets.items():
        for offset in range(0, len(items), chunk):
            chunked[(pass_idx, offset // chunk, local_sid, up)] = items[offset : offset + chunk]
    return [item for ckey in sorted(chunked) for item in chunked[ckey]]


def group_local_jobs_by_model(
    jobs: Sequence[Mapping[str, Any]],
    *,
    local_slots: set[str],
    resolved_local: Mapping[str, str] | None = None,
    slot_upstreams: Mapping[str, str] | None = None,
    batch_size: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition jobs into concurrent cloud jobs and model-grouped local batches."""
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
    grouped_local = _flatten_local_buckets(local_buckets, chunk)
    tagged_local = mark_local_cold_load_jobs(
        grouped_local,
        local_slots=local_slots,
        resolved_local=resolved,
        slot_upstreams=upstreams,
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
    "LOCAL_ROUND_ROBIN_BATCH_SIZE",
    "append_discovered_local_variants",
    "clean_slots",
    "deduplicate_local_slots",
    "discover_local_tag_variants",
    "discovered_local_pairs",
    "group_local_jobs_by_model",
    "mark_local_cold_load_jobs",
    "resolved_backends",
]
