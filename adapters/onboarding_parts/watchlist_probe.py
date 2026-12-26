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
    save_model_watchlist,
    summarize_watchlist_state,
)
from adapters.onboarding_parts.provider_cache import (
    load_provider_models_cache,
    resolve_provider_cache_path,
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

_INTERNAL_FAULT_CLASSES: frozenset[str] = frozenset(
    {"INTERNAL_PARAM", "INTERNAL_ROUTING", "INTERNAL_ADAPTER"}
)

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
) -> dict[str, Any]:
    """Run bounded 8-token health probes on due watchlist models and graduate recoveries."""
    pol = policy or load_outage_watchlist_policy()
    due = list_due_watchlist_entries(state, now=now)
    if max_probes is not None and max_probes >= 0:
        due = due[:max_probes]
    resolver = secret_resolver or build_default_secret_resolver_registry(
        secrets_catalog=secrets_catalog
    )
    adapter = GenericCatalogModelAdapter.for_catalog_models(models_catalog)
    transport = http_transport or urllib_http_transport
    graduated: list[dict[str, Any]] = []
    still_unavailable: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for entry in due:
        prov = str(entry.get("provider") or "").strip()
        up = str(entry.get("upstream_model") or "").strip()
        slot = _find_slot_for_entry(entry, models_catalog)
        if slot is None:
            skipped.append({"provider": prov, "upstream_model": up, "reason": "no_configured_slot"})
            continue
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
            if grad := graduate_watchlist_model(state, provider=prov, upstream_model=up, now=now):
                graduated.append(grad)
        else:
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
    provider_models = _provider_models_from_cache(load_provider_models_cache(cache_path))
    deferred_summary = collect_deferred_modality_models(
        provider_models,
        active_harnesses=opts.get("active_modality_harnesses"),
        catalogs_dir=root_path / "catalogs",
    )
    return watchlist_summary, deferred_summary


def is_outage_run(run: Mapping[str, Any], policy: OutageWatchlistPolicy | None = None) -> bool:
    """Return True when a drafter run reflects an upstream outage for watchlist tracking."""
    if run.get("fault_owner") == "checker" or run.get("checker_infra"):
        return False
    pol = policy or load_outage_watchlist_policy()
    fc = str(run.get("fault_class") or "").strip().upper()
    if fc in _INTERNAL_FAULT_CLASSES or fc in {"SKIPPED_POOL_COOLING", "UPSTREAM_ACCESS_GATE"}:
        return False
    reason = str(run.get("failure_reason") or "").strip().lower()
    if reason in {"rate_limit_exceeded", "billing_required", "skipped_pool_cooling"}:
        return False
    code = run.get("last_http_status")
    has_code = (
        isinstance(code, int) and not isinstance(code, bool) and code in pol.outage_status_codes
    )
    return bool(
        has_code
        or bool(run.get("job_timed_out"))
        or bool(run.get("dead_model"))
        or reason in pol.outage_failure_reasons
        or fc in pol.outage_fault_classes
    )


def _slot_maps(models_catalog: Any) -> tuple[dict[str, str], dict[str, str]]:
    raw = (
        models_catalog.get("models", [])
        if isinstance(models_catalog, Mapping)
        else (list(models_catalog) if isinstance(models_catalog, Sequence) else [])
    )
    prov_map: dict[str, str] = {}
    up_map: dict[str, str] = {}
    for entry in raw:
        if isinstance(entry, Mapping) and (mid := str(entry.get("model_id") or "").strip()):
            prov_map[mid] = str(entry.get("provider") or "").strip()
            up_map[mid] = str(entry.get("upstream_model") or "").strip()
    return prov_map, up_map


def sync_watchlist_from_runs(  # noqa: PLR0913
    runs: Sequence[Mapping[str, Any]],
    *,
    models_catalog: Any,
    watchlist_path: Path | str | None = None,
    workspace_root: Path | None = None,
    now: float | None = None,
    policy: OutageWatchlistPolicy | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Record runtime outages into ``model_watchlist.json`` and graduate recovered models."""
    path = resolve_model_watchlist_path(watchlist_path, workspace_root=workspace_root)
    if path is None:
        return {"recorded": [], "graduated": []}
    pol = policy or load_outage_watchlist_policy()
    prov_map, up_map = _slot_maps(models_catalog)
    state = load_model_watchlist(path)
    recorded: list[dict[str, Any]] = []
    graduated: list[dict[str, Any]] = []
    for run in runs:
        base_slot = str(run.get("base_slot_id") or run.get("slot_id") or "").strip()
        prov = prov_map.get(base_slot, "")
        up = str(
            run.get("upstream_model_override")
            or run.get("upstream_model")
            or up_map.get(base_slot, "")
        ).strip()
        if not prov or not up:
            continue
        if is_outage_run(run, pol):
            rec = record_watchlist_outage(
                state,
                provider=prov,
                upstream_model=up,
                slot_id=base_slot,
                status_code=run.get("last_http_status"),
                failure_reason=str(run.get("failure_reason") or ""),
                fault_class=str(run.get("fault_class") or ""),
                detail=str(run.get("last_error_reason") or ""),
                now=now,
                policy=pol,
            )
            if rec is not None:
                recorded.append(rec)
        elif str(run.get("status") or "") == "ok" and (
            grad := graduate_watchlist_model(state, provider=prov, upstream_model=up, now=now)
        ):
            graduated.append(grad)
    if recorded or graduated:
        save_model_watchlist(path, state)
    return {"recorded": recorded, "graduated": graduated}


def attach_doctor_lifecycle_views(
    report: dict[str, Any], opts: Mapping[str, Any]
) -> dict[str, Any]:
    """Attach read-only watchlist and deferred-modality views onto a doctor report."""
    wl_view, deferred_view = collect_doctor_lifecycle_views(opts)
    report["model_watchlist"] = wl_view
    report["deferred_modality_models"] = deferred_view
    return report


__all__ = [
    "attach_doctor_lifecycle_views",
    "collect_doctor_lifecycle_views",
    "is_outage_run",
    "probe_due_watchlist_models",
    "sync_watchlist_from_runs",
]
