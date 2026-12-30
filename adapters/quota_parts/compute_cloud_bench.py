"""Read-only compute-cloud bench assembly and plain-English rendering."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.model_check_parts.model_lineage import (
    canonical_provider_key,
    derive_runtime_host,
    normalize_model_lineage,
)
from adapters.onboarding_parts.provider_cache import (
    DEFAULT_PROVIDER_MODELS_CACHE_PATH,
    load_provider_models_cache,
)
from adapters.quota_parts.compute_cloud_bench_view import (
    collect_cross_host_lineages,
    format_cross_host_section,
    is_slot_bench_eligible,
    provider_bench_lines,
    rank_provider_rows,
    ready_provider_pools,
    ready_slot_id_set,
)
from adapters.quota_parts.compute_cloud_headroom import index_quota_rows, slot_headroom_ratio
from adapters.quota_parts.compute_cloud_policy import (
    ComputeCloudRoutingPolicy,
    load_compute_cloud_policy,
    token_efficiency,
)
from adapters.quota_parts.compute_cloud_signals import (
    DEFAULT_FEEDBACK_PATH,
    DEFAULT_WAREHOUSE_PATH,
    discovered_model_entries,
    feedback_signals,
    load_json_mapping,
    lookup_warehouse_signal,
    sample_count,
    warehouse_signals,
)
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import redact_payload_values

DEFAULT_MODELS_CATALOG_PATH = Path("catalogs/models.json")


def _chat_capable(
    model_id: str,
    provider: str,
    catalogs_dir: Path | None,
    metadata: Mapping[str, Any] | None = None,
) -> bool:
    from adapters.eval_parts.modality import is_chat_capable_model  # noqa: PLC0415

    return is_chat_capable_model(
        model_id, provider, model_metadata=metadata, catalogs_dir=catalogs_dir
    )


def _models(
    catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    raw = catalog.get("models", []) if isinstance(catalog, Mapping) else catalog
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [dict(m) for m in raw if isinstance(m, Mapping) and str(m.get("model_id") or "").strip()]


def _quality(stats: Mapping[str, Any]) -> float:
    raw = stats.get("pass_rate", stats.get("capability_pass_rate"))
    return float(raw) if isinstance(raw, int | float) and not isinstance(raw, bool) else 0.0


def _bench_row(  # noqa: PLR0913
    entry: Mapping[str, Any],
    *,
    stats: Mapping[str, Any],
    headroom: float,
    policy: ComputeCloudRoutingPolicy | None,
    discovered: bool = False,
    upstream_override: str | None = None,
) -> dict[str, Any]:
    sid = str(entry.get("model_id") or entry.get("slot_id") or "").strip() or None
    ep = str(entry.get("endpoint_url") or "").strip() or None
    provider = (
        canonical_provider_key(str(entry.get("provider") or ""), slot_id=sid, endpoint_url=ep)
        or "unspecified"
    )
    upstream = (upstream_override or str(entry.get("upstream_model") or "")).strip()
    observed = stats.get("avg_output_tokens")
    baseline = policy.target_output_tokens_baseline if policy is not None else 1
    efficiency = token_efficiency(
        float(observed) if isinstance(observed, int | float) else None, baseline
    )
    runs = 0 if discovered else sample_count(stats)
    return {
        "slot_id": None if discovered else sid,
        "provider": provider,
        "upstream_model": upstream or None,
        "canonical_lineage": normalize_model_lineage(upstream or None),
        "runtime_host": derive_runtime_host(provider, slot_id=sid, endpoint_url=ep),
        "pass_rate": 0.0 if discovered else _quality(stats),
        "capability_runs": runs,
        "sample_count": runs,
        "headroom_ratio": round(headroom, 4),
        "token_efficiency": 1.0 if discovered else round(efficiency, 4),
        "discovered": discovered,
    }


def _append_discovered(  # noqa: PLR0913
    rows: list[dict[str, Any]],
    *,
    provider: str,
    cache: Mapping[str, Any],
    headroom: float,
    catalogs_dir: Path | None,
    entry: Mapping[str, Any],
) -> None:
    known = {str(row.get("upstream_model") or "") for row in rows}
    for discovered, metadata in discovered_model_entries(cache, provider):
        chat_ok = _chat_capable(discovered, provider, catalogs_dir, metadata)
        if discovered in known or not chat_ok:
            continue
        rows.append(
            _bench_row(
                entry,
                stats={},
                headroom=headroom,
                policy=None,
                discovered=True,
                upstream_override=discovered,
            )
        )


def _eligible_slot(
    entry: Mapping[str, Any],
    catalogs_dir: Path | None,
    *,
    ready_ids: set[str] | None = None,
    upstream_override: str | None = None,
) -> bool:
    return is_slot_bench_eligible(
        entry,
        ready_ids=ready_ids,
        upstream_override=upstream_override,
        chat_checker=lambda up, prov: _chat_capable(up, prov, catalogs_dir),
    )


def _collect_provider_rows(  # noqa: PLR0913
    catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    *,
    fb_rows: Mapping[str, Mapping[str, Any]],
    warehouse: Mapping[str, Mapping[str, Any]],
    quota_rows: Mapping[str, Mapping[str, Any]],
    leases: Mapping[str, Any],
    cache: Mapping[str, Any],
    policy: ComputeCloudRoutingPolicy | None,
    catalogs_dir: Path | None,
    ready_ids: set[str] | None,
    resolved_local: Mapping[str, str] | None,
    now: float | None,
    quota_engine: Any = None,
) -> dict[str, list[dict[str, Any]]]:
    from adapters.quota_engine.compat_bridge import engine_slot_headroom_and_signal  # noqa: PLC0415

    by_provider: dict[str, list[dict[str, Any]]] = {}
    provider_entry: dict[str, Mapping[str, Any]] = {}
    provider_headroom: dict[str, float] = {}
    local_map = resolved_local if isinstance(resolved_local, Mapping) else {}
    for entry in _models(catalog):
        sid = str(entry["model_id"])
        up_ovr = str(local_map.get(sid) or "").strip() or None
        if not _eligible_slot(entry, catalogs_dir, ready_ids=ready_ids, upstream_override=up_ovr):
            continue
        ep = str(entry.get("endpoint_url") or "").strip() or None
        provider = (
            canonical_provider_key(str(entry.get("provider") or ""), slot_id=sid, endpoint_url=ep)
            or "unspecified"
        )
        eff_upstream = up_ovr or str(entry.get("upstream_model") or "").strip() or None
        wh_stats = lookup_warehouse_signal(warehouse, sid, eff_upstream)
        stats = {**dict(fb_rows.get(sid, {})), **wh_stats}
        headroom = slot_headroom_ratio(entry, quota_rows, leases, now=now)
        if quota_engine is not None and provider != "local_gpu":
            eh, _mult = engine_slot_headroom_and_signal(
                entry, upstream_model=eff_upstream, engine=quota_engine, now=now
            )
            headroom = min(headroom, eh)
        by_provider.setdefault(provider, []).append(
            _bench_row(
                entry, stats=stats, headroom=headroom, policy=policy, upstream_override=up_ovr
            )
        )
        provider_entry[provider] = entry
        provider_headroom[provider] = max(provider_headroom.get(provider, 0.0), headroom)
    for provider, rows in by_provider.items():
        _append_discovered(
            rows,
            provider=provider,
            cache=cache,
            headroom=provider_headroom.get(provider, 1.0),
            catalogs_dir=catalogs_dir,
            entry=provider_entry.get(provider, {"provider": provider}),
        )
    return by_provider


def _resolve_catalog(
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    models_catalog_path: Path | None,
) -> Mapping[str, Any] | Sequence[Mapping[str, Any]]:
    if models_catalog is not None:
        return models_catalog
    loaded, err = load_catalog_payload(models_catalog_path or DEFAULT_MODELS_CATALOG_PATH)
    return loaded if err is None and loaded is not None else {}


def _bench_cap(policy: ComputeCloudRoutingPolicy | None, by_provider: Mapping[str, list]) -> int:
    if policy is not None:
        return policy.max_bench_models_per_provider
    return max((len(rows) for rows in by_provider.values()), default=1)


def build_provider_model_bench(  # noqa: PLR0913
    *,
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    models_catalog_path: Path | None = None,
    provider_cache_path: Path | None = None,
    warehouse_path: Path | None = None,
    feedback: Mapping[str, Any] | None = None,
    feedback_path: Path | None = None,
    quota_state: Mapping[str, Any] | None = None,
    admission_snapshot: Mapping[str, Any] | None = None,
    policy: ComputeCloudRoutingPolicy | None = None,
    catalogs_dir: Path | None = None,
    ready_slot_ids: Sequence[str] | None = None,
    ready_local_slots: Sequence[str] | None = None,
    ready_cloud_slots: Sequence[str] | None = None,
    resolved_local_models: Mapping[str, str] | None = None,
    now: float | None = None,
    quota_engine: Any = None,
) -> dict[str, Any]:
    """Build a redacted per-provider ranked compute-cloud bench from catalogs and telemetry."""
    pol = policy or load_compute_cloud_policy()
    cache_path = provider_cache_path or DEFAULT_PROVIDER_MODELS_CACHE_PATH
    fb = (
        feedback
        if isinstance(feedback, Mapping)
        else load_json_mapping(feedback_path or DEFAULT_FEEDBACK_PATH)
    )
    ready_ids = ready_slot_id_set(ready_local_slots, ready_cloud_slots, ready_slot_ids)
    by_provider = _collect_provider_rows(
        _resolve_catalog(models_catalog, models_catalog_path),
        fb_rows=feedback_signals(fb),
        warehouse=warehouse_signals(warehouse_path or DEFAULT_WAREHOUSE_PATH),
        quota_rows=index_quota_rows(quota_state),
        leases=admission_snapshot if isinstance(admission_snapshot, Mapping) else {},
        cache=load_provider_models_cache(cache_path if cache_path.is_file() else None),
        policy=pol,
        catalogs_dir=catalogs_dir,
        ready_ids=ready_ids,
        resolved_local=resolved_local_models,
        now=now,
        quota_engine=quota_engine,
    )
    ranked = {
        prov: rank_provider_rows(rows, _bench_cap(pol, by_provider))
        for prov, rows in by_provider.items()
    }
    ready = ready_provider_pools(ranked, ready_ids)
    cross_host = collect_cross_host_lineages(ranked)
    payload = {
        "providers": ranked,
        "ready_pools": ready,
        "cross_host_lineages": cross_host,
        "catalogs_mutated": False,
    }
    return dict(redact_payload_values(payload, redact_pii=True))


def attach_compute_cloud_doctor_report(
    report: dict[str, Any],
    models_catalog: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Attach a read-only compute-cloud bench backed by ``UnifiedQuotaEngine``."""
    from adapters.quota_engine.compat_bridge import shared_quota_engine  # noqa: PLC0415

    report["compute_cloud_bench"] = build_provider_model_bench(
        models_catalog=models_catalog,
        quota_engine=shared_quota_engine(),
        ready_local_slots=report.get("ready_local_slots"),
        ready_cloud_slots=report.get("ready_cloud_slots"),
        resolved_local_models=report.get("resolved_local_models"),
    )
    report["catalogs_mutated"] = False
    return report


def format_compute_cloud_bench(bench: Mapping[str, Any]) -> str:
    """Render a concise, redacted, plain-English Compute Cloud Bench summary."""
    redacted = dict(redact_payload_values(dict(bench), redact_pii=True))
    raw_providers = redacted.get("providers")
    providers: Mapping[str, Any] = raw_providers if isinstance(raw_providers, Mapping) else {}
    raw_ready = redacted.get("ready_pools")
    ready = raw_ready if isinstance(raw_ready, list) else []
    raw_cross = redacted.get("cross_host_lineages")
    cross_host = (
        raw_cross if isinstance(raw_cross, list) else collect_cross_host_lineages(providers)
    )
    lines = [
        "=== Compute Cloud Bench ===",
        f"Ready pools: {', '.join(str(item) for item in ready) if ready else 'none'}",
        f"Catalogs mutated: {bool(redacted.get('catalogs_mutated'))}",
    ]
    for provider, rows in sorted(providers.items()):
        if isinstance(rows, list):
            lines.extend(
                provider_bench_lines(
                    str(provider), rows, ready_providers=ready, cross_host=cross_host
                )
            )
    lines.extend(format_cross_host_section(cross_host))
    return "\n".join(lines)


__all__ = [
    "attach_compute_cloud_doctor_report",
    "build_provider_model_bench",
    "format_compute_cloud_bench",
    "slot_headroom_ratio",
]
