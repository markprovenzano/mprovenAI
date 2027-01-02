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
    is_local_secret_error,
    list_due_watchlist_entries,
    load_model_watchlist,
    load_outage_watchlist_policy,
    prune_non_chat_watchlist_entries,
    record_watchlist_outage,
    resolve_model_watchlist_path,
    summarize_watchlist_state,
)
from adapters.onboarding_parts.provider_cache import (
    load_provider_models_cache,
    provider_model_metadata_from_cache,
    resolve_provider_cache_path,
)
from adapters.onboarding_parts.provider_probe_helpers import resolve_probe_secret_ref_override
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

_LOCAL_SECRET_ERRORS = (KeyError, PermissionError, ValueError, RuntimeError, OSError)
_TRANSPORT_ERRORS = (AdapterTransportError, TimeoutError, ConnectionError, *_LOCAL_SECRET_ERRORS)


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
        if not isinstance(row, Mapping) or not is_valid_http_endpoint(
            str(row.get("endpoint_url") or "")
        ):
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
    secret_ref_override: str | None = None,
) -> tuple[str, int | None, str]:
    req = build_model_request_from_catalog(
        slot,
        {"role": "watchlist_probe", "prompt": "Reply OK."},
        environment=environment,
        upstream_model_override=upstream_model,
        secret_ref_override=secret_ref_override,
    )
    payload = {
        "model": req.effective_model_name,
        "messages": [{"role": "user", "content": "Reply OK."}],
        "max_tokens": policy.probe_max_tokens,
    }
    try:
        url = adapter.build_request_url(req)
        headers = adapter.build_request_headers(req, secret_resolver=secret_resolver)
    except _LOCAL_SECRET_ERRORS as exc:
        return "secret_unavailable", None, extract_http_error_detail(str(exc))
    try:
        encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
        resp = http_transport(url, headers, encoded, policy.probe_timeout_seconds)
    except _TRANSPORT_ERRORS as exc:
        if isinstance(exc, KeyError | PermissionError) or is_local_secret_error("", str(exc)):
            return "secret_unavailable", None, extract_http_error_detail(str(exc))
        code = exc.status_code if isinstance(exc, AdapterTransportError) else None
        return "outage", code, extract_http_error_detail(str(exc))
    if HTTP_OK_MIN <= resp.status_code <= HTTP_OK_MAX:
        return "ok", resp.status_code, ""
    return "outage", resp.status_code, extract_http_error_detail(resp.body)


def _probe_single_watchlist_entry(
    entry: Mapping[str, Any],
    slot: Mapping[str, Any],
    ctx: Mapping[str, Any],
    secret_ref_override: str | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
    prov = str(entry.get("provider") or "").strip()
    up = str(entry.get("upstream_model") or "").strip()
    outcome, code, detail = _execute_bounded_probe(
        ctx["adapter"],
        slot,
        upstream_model=up,
        secret_resolver=ctx["resolver"],
        http_transport=ctx["transport"],
        policy=ctx["pol"],
        environment=ctx["environment"],
        secret_ref_override=secret_ref_override,
    )
    if outcome == "ok":
        return (
            graduate_watchlist_model(
                ctx["state"], provider=prov, upstream_model=up, now=ctx["now"]
            ),
            None,
            None,
        )
    if outcome == "secret_unavailable":
        return None, None, "secret_unavailable"
    updated = record_watchlist_outage(
        ctx["state"],
        provider=prov,
        upstream_model=up,
        slot_id=str(slot.get("model_id") or ""),
        status_code=code,
        failure_reason=f"http_{code}" if code else "model_unavailable",
        fault_class="UPSTREAM_PROVIDER_FAULT",
        detail=detail,
        now=ctx["now"],
        policy=ctx["pol"],
    )
    return None, updated, None


def _resolve_admitted_watchlist_slot(
    entry: Mapping[str, Any], models_catalog: Any, cooling_set: set[str]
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


def _attempt_due_entry(
    entry: Mapping[str, Any], ctx: Mapping[str, Any]
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    prov = str(entry.get("provider") or "").strip()
    up = str(entry.get("upstream_model") or "").strip()
    slot, skip_reason = _resolve_admitted_watchlist_slot(
        entry, ctx["models_catalog"], ctx["cooling_set"]
    )
    if slot is None:
        return None, None, {"provider": prov, "upstream_model": up, "reason": skip_reason or "skip"}
    ok_s, sref_ovr = resolve_probe_secret_ref_override(
        slot,
        ctx["resolver"],
        resolved_backends=ctx["resolved_backends"],
        preferred_secret_backend=ctx["preferred_secret_backend"],
        secrets_catalog=ctx["secrets_catalog"],
        environment=ctx["environment"],
    )
    if not ok_s:
        return None, None, {"provider": prov, "upstream_model": up, "reason": "secret_unavailable"}
    grad, updated, probe_skip = _probe_single_watchlist_entry(entry, slot, ctx, sref_ovr)
    if probe_skip is not None:
        return None, None, {"provider": prov, "upstream_model": up, "reason": probe_skip}
    return grad, updated, None


def probe_due_watchlist_models(  # noqa: PLR0913
    state: dict[str, Any],
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    *,
    secret_resolver: SecretResolver | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    http_transport: HttpTransportCallable | None = None,
    preferred_secret_backend: str | None = None,
    resolved_backends: Mapping[str, str] | None = None,
    now: float | None = None,
    policy: OutageWatchlistPolicy | None = None,
    environment: str = "local",
    max_probes: int | None = None,
    cooling_providers: Sequence[str] | set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    """Run bounded 8-token health probes on due watchlist models and graduate recoveries."""
    pol = policy or load_outage_watchlist_policy()
    skipped: list[dict[str, Any]] = prune_non_chat_watchlist_entries(state)
    due = list_due_watchlist_entries(state, now=now)
    probe_cap = None if max_probes is None else max(0, int(max_probes))
    cooling = {str(p).strip().lower() for p in (cooling_providers or ()) if str(p).strip()}
    ctx: dict[str, Any] = {
        "state": state,
        "models_catalog": models_catalog,
        "cooling_set": cooling,
        "adapter": GenericCatalogModelAdapter.for_catalog_models(models_catalog),
        "resolver": secret_resolver
        or build_default_secret_resolver_registry(secrets_catalog=secrets_catalog),
        "transport": http_transport or urllib_http_transport,
        "pol": pol,
        "resolved_backends": resolved_backends,
        "preferred_secret_backend": preferred_secret_backend,
        "secrets_catalog": secrets_catalog,
        "environment": environment,
        "now": now,
    }
    graduated, still_unavailable, probed = [], [], 0
    for entry in due:
        if probe_cap is not None and probed >= probe_cap:
            break
        grad, updated, skip_row = _attempt_due_entry(entry, ctx)
        if skip_row is not None:
            skipped.append(skip_row)
            continue
        probed += 1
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
        if prov and isinstance(models := entry.get("discovered_models"), list):
            bucket = grouped.setdefault(prov, [])
            bucket.extend(mid for i in models if (mid := str(i).strip()) and mid not in bucket)
    return grouped


def collect_doctor_lifecycle_views(
    opts: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build read-only watchlist and deferred-modality summaries for ``run_runtime_doctor``."""
    from adapters.eval_parts.execution import modality as _modality  # noqa: PLC0415

    root = Path(opts.get("workspace_root") or Path("."))
    now = float(opts["clock"]()) if callable(opts.get("clock")) else None
    wl_path = resolve_model_watchlist_path(opts.get("watchlist_path"), workspace_root=root)
    wl_summary = summarize_watchlist_state(load_model_watchlist(wl_path), now=now)
    if wl_path is not None:
        wl_summary["watchlist_path"] = wl_path.as_posix()
    cache = load_provider_models_cache(
        resolve_provider_cache_path(opts.get("provider_cache_path"), workspace_root=root)
    )
    deferred = _modality.collect_deferred_modality_models(
        _provider_models_from_cache(cache),
        provider_model_metadata=provider_model_metadata_from_cache(cache),
        active_harnesses=opts.get("active_modality_harnesses"),
        catalogs_dir=root / "catalogs",
    )
    return wl_summary, deferred


def _doctor_resolved_backends(report: Mapping[str, Any], opts: Mapping[str, Any]) -> dict[str, str]:
    if isinstance(raw := opts.get("resolved_backends"), Mapping):
        return {k: v for rk, rv in raw.items() if (k := str(rk).strip()) and (v := str(rv).strip())}
    return {
        mid: b
        for d in (report.get("slot_diagnostics") or ())
        if isinstance(d, Mapping)
        and (mid := str(d.get("model_id") or "").strip())
        and (b := str(d.get("resolved_secret_backend") or "").strip())
    }


def attach_doctor_lifecycle_views(
    report: dict[str, Any], opts: Mapping[str, Any]
) -> dict[str, Any]:
    """Attach watchlist and deferred-modality views, probing due entries only when opted in."""
    if bool(opts.get("probe_watchlist")) and opts.get("models_catalog") is not None:
        pref = str(
            opts.get("preferred_secret_backend") or report.get("default_secret_backend") or ""
        )
        keys = (
            "watchlist_path",
            "secret_resolver",
            "secrets_catalog",
            "http_transport",
            "quota_state",
            "quota_state_path",
        )
        probe_res = run_due_watchlist_probes(
            opts["models_catalog"],
            workspace_root=Path(opts["workspace_root"]) if opts.get("workspace_root") else None,
            preferred_secret_backend=pref.strip() or None,
            resolved_backends=_doctor_resolved_backends(report, opts),
            now=float(opts["clock"]()) if callable(opts.get("clock")) else None,
            environment=str(opts.get("environment") or "local"),
            **{k: opts.get(k) for k in keys},
        )
        if probe_res is not None:
            report["watchlist_probes"] = probe_res
    report["model_watchlist"], report["deferred_modality_models"] = collect_doctor_lifecycle_views(
        opts
    )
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
