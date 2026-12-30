"""Bounded 8-token outage watchlist re-probing and read-only doctor lifecycle views."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.contracts import (
    AdapterTransportError,
    SecretResolver,
    build_model_request_from_catalog,
)
from adapters.onboarding_parts.model_watchlist import (
    OutageWatchlistPolicy,
    graduate_watchlist_model,
    list_due_watchlist_entries,
    load_model_watchlist,
    load_outage_watchlist_policy,
    record_watchlist_outage,
    resolve_model_watchlist_path,
    summarize_watchlist_state,
)
from adapters.onboarding_parts.provider_cache import (
    load_provider_models_cache,
    provider_model_metadata_from_cache,
    resolve_provider_cache_path,
)
from adapters.onboarding_parts.watchlist_sync import (
    cooling_providers_from_quota,
    is_outage_run,
    run_due_watchlist_probes,
    sync_watchlist_from_runs,
)
from adapters.secrets import build_default_secret_resolver_registry
from adapters.transport import (
    GenericCatalogModelAdapter,
    HttpTransportCallable,
    is_valid_http_endpoint,
    urllib_http_transport,
)
from adapters.transport_parts.constants import HTTP_OK_MAX, HTTP_OK_MIN
from adapters.transport_parts.status import extract_http_error_detail

_PROBE_ERRORS = (
    AdapterTransportError,
    TimeoutError,
    ConnectionError,
    OSError,
    PermissionError,
    KeyError,
    ValueError,
    RuntimeError,
)


def _find_slot_for_entry(entry: Mapping[str, Any], models_catalog: Any) -> Mapping[str, Any] | None:
    raw = (
        models_catalog.get("models", [])
        if isinstance(models_catalog, Mapping)
        else (list(models_catalog) if isinstance(models_catalog, Sequence) else [])
    )
    wanted_slot = str(entry.get("slot_id") or "").strip()
    wanted_prov = str(entry.get("provider") or "").strip().lower()
    fallback: Mapping[str, Any] | None = None
    for row in raw:
        if not isinstance(row, Mapping):
            continue
        ep = str(row.get("endpoint_url") or "").strip()
        if not is_valid_http_endpoint(ep):
            continue
        if wanted_slot and str(row.get("model_id") or "").strip() == wanted_slot:
            return row
        if fallback is None and str(row.get("provider") or "").strip().lower() == wanted_prov:
            fallback = row
    return fallback


def _execute_bounded_probe(  # noqa: PLR0913
    adapter: GenericCatalogModelAdapter,
    slot: Mapping[str, Any],
    *,
    upstream_model: str,
    secret_resolver: SecretResolver,
    http_transport: HttpTransportCallable,
    policy: OutageWatchlistPolicy,
    environment: str,
) -> tuple[bool, int | None, str]:
    req = build_model_request_from_catalog(
        slot,
        {"role": "watchlist_probe", "prompt": "Reply OK."},
        environment=environment,
        upstream_model_override=upstream_model,
    )
    payload = {
        "model": req.effective_model_name,
        "messages": [{"role": "user", "content": "Reply OK."}],
        "max_tokens": policy.probe_max_tokens,
    }
    try:
        url = adapter.build_request_url(req)
        headers = adapter.build_request_headers(req, secret_resolver=secret_resolver)
        encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
        resp = http_transport(url, headers, encoded, policy.probe_timeout_seconds)
    except _PROBE_ERRORS as exc:
        code = exc.status_code if isinstance(exc, AdapterTransportError) else None
        return False, code, extract_http_error_detail(str(exc))
    if HTTP_OK_MIN <= resp.status_code <= HTTP_OK_MAX:
        return True, resp.status_code, ""
    return False, resp.status_code, extract_http_error_detail(resp.body)


def _probe_single_watchlist_entry(  # noqa: PLR0913
    entry: Mapping[str, Any],
    *,
    state: dict[str, Any],
    adapter: GenericCatalogModelAdapter,
    slot: Mapping[str, Any],
    resolver: SecretResolver,
    transport: HttpTransportCallable,
    pol: OutageWatchlistPolicy,
    environment: str,
    now: float | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    prov = str(entry.get("provider") or "").strip()
    up = str(entry.get("upstream_model") or "").strip()
    ok, status_code, detail = _execute_bounded_probe(
        adapter,
        slot,
        upstream_model=up,
        secret_resolver=resolver,
        http_transport=transport,
        policy=pol,
        environment=environment,
    )
    if ok:
        return graduate_watchlist_model(state, provider=prov, upstream_model=up, now=now), None
    updated = record_watchlist_outage(
        state,
        provider=prov,
        upstream_model=up,
        slot_id=str(slot.get("model_id") or ""),
        status_code=status_code,
        failure_reason=f"http_{status_code}" if status_code else "model_unavailable",
        fault_class="UPSTREAM_PROVIDER_FAULT",
        detail=detail,
        now=now,
        policy=pol,
    )
    return None, updated


def _resolve_admitted_watchlist_slot(
    entry: Mapping[str, Any],
    models_catalog: Any,
    cooling_set: set[str],
) -> tuple[Mapping[str, Any] | None, str | None]:
    prov = str(entry.get("provider") or "").strip()
    up = str(entry.get("upstream_model") or "").strip()
    if prov.lower() in cooling_set:
        return None, "provider_pool_cooling"
    slot = _find_slot_for_entry(entry, models_catalog)
    if slot is None:
        return None, "no_configured_slot"
    from adapters.quota_engine.compat_bridge import shared_quota_engine  # noqa: PLC0415

    probe_dec = shared_quota_engine().check_admission(slot, upstream_model=up, is_probe=True)
    return (slot, None) if probe_dec.admitted else (None, probe_dec.reason)


def probe_due_watchlist_models(  # noqa: PLR0913
    state: dict[str, Any],
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    *,
    secret_resolver: SecretResolver | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    http_transport: HttpTransportCallable | None = None,
    now: float | None = None,
    policy: OutageWatchlistPolicy | None = None,
    environment: str = "local",
    max_probes: int | None = None,
    cooling_providers: Sequence[str] | set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    """Run bounded 8-token health probes on due watchlist models and graduate recoveries."""
    pol = policy or load_outage_watchlist_policy()
    due = list_due_watchlist_entries(state, now=now)
    cooling_set = {str(p).strip().lower() for p in (cooling_providers or ()) if str(p).strip()}
    probe_cap = None if max_probes is None else max(0, int(max_probes))
    resolver = secret_resolver or build_default_secret_resolver_registry(
        secrets_catalog=secrets_catalog
    )
    adapter = GenericCatalogModelAdapter.for_catalog_models(models_catalog)
    transport = http_transport or urllib_http_transport
    graduated, still_unavailable, skipped = [], [], []
    probed = 0
    for entry in due:
        if probe_cap is not None and probed >= probe_cap:
            break
        slot, skip_reason = _resolve_admitted_watchlist_slot(entry, models_catalog, cooling_set)
        if slot is None:
            skipped.append(
                {
                    "provider": str(entry.get("provider") or "").strip(),
                    "upstream_model": str(entry.get("upstream_model") or "").strip(),
                    "reason": skip_reason or "skipped",
                }
            )
            continue
        probed += 1
        grad, updated = _probe_single_watchlist_entry(
            entry,
            state=state,
            adapter=adapter,
            slot=slot,
            resolver=resolver,
            transport=transport,
            pol=pol,
            environment=environment,
            now=now,
        )
        if grad is not None:
            graduated.append(grad)
        if updated is not None:
            still_unavailable.append(updated)
    return {
        "probed_count": len(graduated) + len(still_unavailable),
        "graduated": graduated,
        "still_unavailable": still_unavailable,
        "skipped": skipped,
        "catalogs_mutated": False,
    }


def _provider_models_from_cache(cache_doc: Mapping[str, Any]) -> dict[str, list[str]]:
    providers = cache_doc.get("providers")
    if not isinstance(providers, Mapping):
        return {}
    grouped: dict[str, list[str]] = {}
    for raw_key, entry in sorted(providers.items()):
        if not isinstance(entry, Mapping) or not entry.get("reachable"):
            continue
        prov = str(entry.get("provider") or "").strip() or str(raw_key).split("|", 1)[0].strip()
        models = entry.get("discovered_models")
        if prov and isinstance(models, list):
            bucket = grouped.setdefault(prov, [])
            for item in models:
                mid = str(item).strip()
                if mid and mid not in bucket:
                    bucket.append(mid)
    return grouped


def collect_doctor_lifecycle_views(
    opts: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build read-only watchlist and deferred-modality summaries for ``run_runtime_doctor``."""
    from adapters.eval_parts.modality import collect_deferred_modality_models  # noqa: PLC0415

    root = opts.get("workspace_root") or Path(".")
    root_path = Path(root)
    clock = opts.get("clock")
    now = float(clock()) if callable(clock) else None
    wl_path = resolve_model_watchlist_path(opts.get("watchlist_path"), workspace_root=root_path)
    wl_state = load_model_watchlist(wl_path)
    watchlist_summary = summarize_watchlist_state(wl_state, now=now)
    if wl_path is not None:
        watchlist_summary["watchlist_path"] = wl_path.as_posix()

    cache_path = resolve_provider_cache_path(
        opts.get("provider_cache_path"), workspace_root=root_path
    )
    cache_doc = load_provider_models_cache(cache_path)
    provider_models = _provider_models_from_cache(cache_doc)
    provider_meta = provider_model_metadata_from_cache(cache_doc)
    deferred_summary = collect_deferred_modality_models(
        provider_models,
        provider_model_metadata=provider_meta,
        active_harnesses=opts.get("active_modality_harnesses"),
        catalogs_dir=root_path / "catalogs",
    )
    return watchlist_summary, deferred_summary


def attach_doctor_lifecycle_views(
    report: dict[str, Any], opts: Mapping[str, Any]
) -> dict[str, Any]:
    """Attach watchlist and deferred-modality views, probing due entries only when opted in."""
    if bool(opts.get("probe_watchlist")) and opts.get("models_catalog") is not None:
        clock = opts.get("clock")
        now = float(clock()) if callable(clock) else None
        probe_res = run_due_watchlist_probes(
            opts["models_catalog"],
            watchlist_path=opts.get("watchlist_path"),
            workspace_root=Path(opts["workspace_root"]) if opts.get("workspace_root") else None,
            secret_resolver=opts.get("secret_resolver"),
            secrets_catalog=opts.get("secrets_catalog"),
            http_transport=opts.get("http_transport"),
            quota_state=opts.get("quota_state"),
            quota_state_path=opts.get("quota_state_path"),
            now=now,
            environment=str(opts.get("environment") or "local"),
        )
        if probe_res is not None:
            report["watchlist_probes"] = probe_res
    wl_view, deferred_view = collect_doctor_lifecycle_views(opts)
    report["model_watchlist"] = wl_view
    report["deferred_modality_models"] = deferred_view
    return report


__all__ = [
    "attach_doctor_lifecycle_views",
    "collect_doctor_lifecycle_views",
    "cooling_providers_from_quota",
    "is_outage_run",
    "probe_due_watchlist_models",
    "run_due_watchlist_probes",
    "sync_watchlist_from_runs",
]
