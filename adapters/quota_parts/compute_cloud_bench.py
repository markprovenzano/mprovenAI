"""Read-only compute-cloud bench assembly and plain-English rendering."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.model_check_parts.model_lineage import (
    derive_runtime_host,
    is_local_runtime_host,
    normalize_model_lineage,
)
from adapters.onboarding_parts.provider_cache import (
    DEFAULT_PROVIDER_MODELS_CACHE_PATH,
    load_provider_models_cache,
)
from adapters.quota_parts.admission_types import slot_identity
from adapters.quota_parts.compute_cloud_headroom import (
    cloud_headroom_ratio,
    cooling_seconds,
    index_quota_rows,
    local_headroom_ratio,
)
from adapters.quota_parts.compute_cloud_policy import (
    ComputeCloudRoutingPolicy,
    load_compute_cloud_policy,
    token_efficiency,
)
from adapters.quota_parts.compute_cloud_signals import (
    DEFAULT_FEEDBACK_PATH,
    DEFAULT_WAREHOUSE_PATH,
    discovered_models,
    feedback_signals,
    load_json_mapping,
    warehouse_signals,
)
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import redact_payload_values

DEFAULT_MODELS_CATALOG_PATH = Path("catalogs/models.json")
_SELECTABLE_STATUSES = frozenset({"active", "planned", "candidate"})


def _chat_capable(model_id: str, provider: str, catalogs_dir: Path | None) -> bool:
    from adapters.eval_parts.modality import is_chat_capable_model  # noqa: PLC0415

    return is_chat_capable_model(model_id, provider, catalogs_dir=catalogs_dir)


def _models(
    catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    raw = catalog.get("models", []) if isinstance(catalog, Mapping) else catalog
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [dict(m) for m in raw if isinstance(m, Mapping) and str(m.get("model_id") or "").strip()]


def _lease_count(leases: Mapping[str, Any] | None, group: str, key: str) -> int:
    table = leases.get(group) if isinstance(leases, Mapping) else None
    return int(table.get(key) or 0) if isinstance(table, Mapping) else 0


def slot_headroom_ratio(
    entry: Mapping[str, Any],
    quota_rows: Mapping[str, Mapping[str, Any]],
    leases: Mapping[str, Any] | None = None,
) -> float:
    """Return live headroom for one catalog slot from quota rows and active leases."""
    ident = slot_identity(entry)
    pool_row = quota_rows.get(ident["pool_key"]) or quota_rows.get(ident["bucket_key"])
    cooling = cooling_seconds(pool_row) > 0.0
    local = ident["is_local"] or is_local_runtime_host(
        ident["provider"], slot_id=ident["slot_id"], endpoint_url=ident["endpoint_url"]
    )
    if local:
        return local_headroom_ratio(
            cooling=cooling, active_leases=_lease_count(leases, "active_host_leases", ident["host"])
        )
    return cloud_headroom_ratio(
        pool_row,
        entry,
        in_flight=_lease_count(leases, "active_pool_leases", ident["pool_key"]),
    )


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
    provider = str(entry.get("provider") or "unspecified").strip() or "unspecified"
    upstream = (upstream_override or str(entry.get("upstream_model") or "")).strip()
    observed = stats.get("avg_output_tokens")
    baseline = policy.target_output_tokens_baseline if policy is not None else 1
    efficiency = token_efficiency(
        float(observed) if isinstance(observed, int | float) else None, baseline
    )
    return {
        "slot_id": None if discovered else sid,
        "provider": provider,
        "upstream_model": upstream or None,
        "canonical_lineage": normalize_model_lineage(upstream or None),
        "runtime_host": derive_runtime_host(
            provider, slot_id=sid, endpoint_url=str(entry.get("endpoint_url") or "") or None
        ),
        "pass_rate": 0.0 if discovered else _quality(stats),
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
    for discovered in discovered_models(cache, provider):
        chat_ok = _chat_capable(discovered, provider, catalogs_dir)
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


def _rank_provider_rows(rows: list[dict[str, Any]], cap: int) -> list[dict[str, Any]]:
    ordered = sorted(
        rows,
        key=lambda row: (
            -float(row.get("pass_rate") or 0.0),
            -float(row.get("headroom_ratio") or 0.0),
            -float(row.get("token_efficiency") or 0.0),
            str(row.get("slot_id") or row.get("upstream_model") or ""),
        ),
    )
    return ordered[: max(1, cap)]


def _eligible_slot(entry: Mapping[str, Any], catalogs_dir: Path | None) -> bool:
    if str(entry.get("status") or "").strip().lower() not in _SELECTABLE_STATUSES:
        return False
    provider = str(entry.get("provider") or "unspecified").strip() or "unspecified"
    upstream = str(entry.get("upstream_model") or "").strip()
    return not upstream or _chat_capable(upstream, provider, catalogs_dir)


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
) -> dict[str, list[dict[str, Any]]]:
    by_provider: dict[str, list[dict[str, Any]]] = {}
    provider_entry: dict[str, Mapping[str, Any]] = {}
    provider_headroom: dict[str, float] = {}
    for entry in _models(catalog):
        if not _eligible_slot(entry, catalogs_dir):
            continue
        provider = str(entry.get("provider") or "unspecified").strip() or "unspecified"
        sid = str(entry["model_id"])
        stats = {**dict(fb_rows.get(sid, {})), **dict(warehouse.get(sid, {}))}
        headroom = slot_headroom_ratio(entry, quota_rows, leases)
        by_provider.setdefault(provider, []).append(
            _bench_row(entry, stats=stats, headroom=headroom, policy=policy)
        )
        provider_entry[provider] = entry
        provider_headroom[provider] = headroom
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
) -> dict[str, Any]:
    """Build a redacted per-provider ranked compute-cloud bench from catalogs and telemetry."""
    pol = policy or load_compute_cloud_policy()
    cache_path = provider_cache_path or DEFAULT_PROVIDER_MODELS_CACHE_PATH
    fb = (
        feedback
        if isinstance(feedback, Mapping)
        else load_json_mapping(feedback_path or DEFAULT_FEEDBACK_PATH)
    )
    by_provider = _collect_provider_rows(
        _resolve_catalog(models_catalog, models_catalog_path),
        fb_rows=feedback_signals(fb),
        warehouse=warehouse_signals(warehouse_path or DEFAULT_WAREHOUSE_PATH),
        quota_rows=index_quota_rows(quota_state),
        leases=admission_snapshot if isinstance(admission_snapshot, Mapping) else {},
        cache=load_provider_models_cache(cache_path if cache_path.is_file() else None),
        policy=pol,
        catalogs_dir=catalogs_dir,
    )
    ranked = {
        prov: _rank_provider_rows(rows, _bench_cap(pol, by_provider))
        for prov, rows in by_provider.items()
    }
    ready = [
        prov
        for prov, rows in ranked.items()
        if any(float(row.get("headroom_ratio") or 0.0) > 0.0 for row in rows)
    ]
    payload = {"providers": ranked, "ready_pools": sorted(ready), "catalogs_mutated": False}
    return dict(redact_payload_values(payload, redact_pii=True))


def _provider_bench_lines(provider: str, rows: Sequence[Any]) -> list[str]:
    if not rows or not isinstance(rows[0], Mapping):
        return []
    top = rows[0]
    headroom = float(top.get("headroom_ratio") or 0.0)
    status = "ready" if headroom > 0.0 else "cooling"
    model = str(top.get("slot_id") or top.get("upstream_model") or "model")
    lines = [f"{provider}: {status}, headroom {headroom:.2f}, top verified {model}"]
    alts = [
        str(row.get("canonical_lineage") or "")
        for row in rows
        if isinstance(row, Mapping) and row.get("canonical_lineage")
    ]
    if alts:
        lines.append(f"  Cross-host lineage: {', '.join(dict.fromkeys(alts))}")
    return lines


def attach_compute_cloud_doctor_report(
    report: dict[str, Any],
    models_catalog: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Attach a read-only compute-cloud bench onto a doctor report with catalogs unchanged."""
    from adapters.quota_parts.state import (  # noqa: PLC0415
        load_quota_state,
        resolve_quota_state_path,
    )

    quota_path = resolve_quota_state_path()
    quota_state = load_quota_state(quota_path) if quota_path.is_file() else None
    report["compute_cloud_bench"] = build_provider_model_bench(
        models_catalog=models_catalog, quota_state=quota_state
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
    lines = [
        "=== Compute Cloud Bench ===",
        f"Ready pools: {', '.join(str(item) for item in ready) if ready else 'none'}",
        f"Catalogs mutated: {bool(redacted.get('catalogs_mutated'))}",
    ]
    for provider, rows in sorted(providers.items()):
        if isinstance(rows, list):
            lines.extend(_provider_bench_lines(str(provider), rows))
    return "\n".join(lines)


__all__ = [
    "attach_compute_cloud_doctor_report",
    "build_provider_model_bench",
    "format_compute_cloud_bench",
    "slot_headroom_ratio",
]
