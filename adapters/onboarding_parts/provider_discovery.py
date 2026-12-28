"""24-hour TTL cloud provider ``/models`` discovery probing and catalog diffing."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.contracts import SecretResolver
from adapters.secrets import build_default_secret_resolver_registry
from adapters.transport import GenericCatalogModelAdapter, HttpProbeCallable
from adapters.transport_parts.endpoint_vars import rewrite_endpoint_secret_vars_backend
from mprovenAI.harness.runtime_policy import redact_payload_values

from .discovery_url_probe import probe_models_discovery_url
from .provider_cache import (
    DEFAULT_PROVIDER_CACHE_TTL_SECONDS,
    DEFAULT_PROVIDER_MODELS_CACHE_PATH,
    PROVIDER_MODELS_CACHE_ENV,
    build_provider_summary,
    format_provider_discovery_line,
    is_cache_entry_fresh,
    is_partial_listing_drop,
    load_provider_models_cache,
    lookup_cached_provider_entry,
    provider_cache_key,
    resolve_provider_cache_path,
    save_provider_models_cache,
)
from .provider_probe_helpers import (
    active_backend_ids,
    collect_cataloged_and_retired,
    load_warehouse_evaluated_keys,
    load_watchlisted_and_excluded_keys,
    resolve_secret_for_slot,
    rewrite_secret_backend,
    select_active_cloud_providers,
    slot_health_paths,
)
from .slots import _normalize_model_entries

DEFAULT_SAMPLE_NEW_MODELS = 5
DEFAULT_CLOUD_PROBE_TIMEOUT_SECONDS = 5  # safety-invariant: bounded cloud listing probe timeout


def _extract_probe_models_and_meta(result: Any) -> tuple[list[str], dict[str, dict[str, Any]]]:
    if not isinstance(result, Mapping):
        return [], {}
    raw_m, raw_meta = result.get("discovered_models"), result.get("discovered_model_metadata")
    models = (
        list(dict.fromkeys(str(m).strip() for m in raw_m if str(m).strip()))
        if isinstance(raw_m, list)
        else []
    )
    meta = (
        {
            str(k).strip(): dict(v)
            for k, v in raw_meta.items()
            if str(k).strip() and isinstance(v, Mapping) and v
        }
        if isinstance(raw_meta, Mapping)
        else {}
    )
    return models, meta


def _probe_cloud_provider(  # noqa: PLR0913
    adapter: GenericCatalogModelAdapter,
    slot: Mapping[str, Any],
    *,
    secret_resolver: SecretResolver | None,
    backend: str | None,
    environment: str,
    timeout_seconds: int,
    now_epoch: float,
    endpoint: str,
    probe_transport: HttpProbeCallable | None = None,
) -> dict[str, Any]:
    raw_ref = str(slot.get("secret_ref") or "").strip() or None
    effective_slot = dict(slot)
    if rewritten_vars := rewrite_endpoint_secret_vars_backend(
        slot.get("endpoint_secret_vars"), backend
    ):
        effective_slot["endpoint_secret_vars"] = rewritten_vars
    discovery_probe = probe_models_discovery_url(
        adapter,
        effective_slot,
        secret_resolver=secret_resolver,
        environment=environment,
        timeout_seconds=timeout_seconds,
        probe_transport=probe_transport,
    )
    result = discovery_probe or adapter.probe_endpoint_reachability(
        effective_slot,
        secret_resolver=secret_resolver,
        environment=environment,
        secret_ref_override=rewrite_secret_backend(raw_ref, backend),
        health_paths=slot_health_paths(slot),
        timeout_seconds=max(1, int(timeout_seconds)),
    )
    models, meta_map = _extract_probe_models_and_meta(result)
    entry: dict[str, Any] = {
        "provider": str(slot.get("provider") or "").strip(),
        "endpoint_url": endpoint,
        "fetched_at_utc": datetime.fromtimestamp(now_epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "fetched_epoch": round(now_epoch, 3),
        "reachable": bool(result.get("reachable")),
        "status_code": result.get("status_code"),
        "discovered_models": models,
        "error": result.get("error"),
    }
    if meta_map:
        entry["discovered_model_metadata"] = meta_map
    return entry


def _resolve_provider_entry(
    target: tuple[str, str, Mapping[str, Any], str | None],
    cached_providers: dict[str, Any],
    ctx: Mapping[str, Any],
) -> tuple[Mapping[str, Any], str, bool, str | None, bool] | None:
    """Resolve one provider from cache or live probe with >50% partial-listing guard."""
    prov, ep, slot, backend = target
    cache_key = provider_cache_key(prov, ep)
    legacy_key, existing = lookup_cached_provider_entry(cached_providers, prov, ep)
    if (
        not ctx["refresh"]
        and isinstance(existing, Mapping)
        and is_cache_entry_fresh(
            existing, endpoint=ep, now_epoch=ctx["now_epoch"], ttl_seconds=ctx["ttl_seconds"]
        )
    ):
        return existing, "cache", False, None, False
    effective_backend = ctx.get("preferred_secret_backend") or backend
    ready, eff_b = resolve_secret_for_slot(
        slot, ctx["resolver"], effective_backend, ctx["environment"], ctx["catalog_backends"]
    )
    if not ready:
        return None
    fresh = _probe_cloud_provider(
        ctx["adapter"],
        slot,
        secret_resolver=ctx["resolver"],
        backend=eff_b,
        environment=ctx["environment"],
        timeout_seconds=ctx["timeout_seconds"],
        now_epoch=ctx["now_epoch"],
        endpoint=ep,
        probe_transport=ctx.get("probe_transport"),
    )
    if isinstance(existing, Mapping) and is_partial_listing_drop(existing, fresh):
        prev_n = len(existing.get("discovered_models") or ())
        live_n = len(fresh.get("discovered_models") or ())
        note = f"Retained cached {prev_n} model(s); live listing returned {live_n} (>50% drop)."
        return existing, "cache_retained_partial_guard", True, note, False
    if legacy_key and legacy_key != cache_key:
        cached_providers.pop(legacy_key, None)
    cached_providers[cache_key] = fresh
    return fresh, "live", False, None, True


def _sum_row_int(rows: Sequence[Mapping[str, Any]], key: str) -> int:
    return sum(int(r.get(key) or 0) for r in rows)


def _build_discovery_report(
    resolved_cache: Path | None,
    rows: Sequence[Mapping[str, Any]],
    *,
    ttl_seconds: int,
    refresh: bool,
    counts: tuple[int, int],
) -> dict[str, Any]:
    cache_hits, probed_live = counts
    reappeared_rows = [
        {
            "provider": r["provider"],
            "endpoint_url": r.get("endpoint_url"),
            "models": list(r["reappeared_retired"]),
        }
        for r in rows
        if r.get("reappeared_retired")
    ]
    report: dict[str, Any] = {
        "cache_path": resolved_cache.as_posix() if resolved_cache is not None else None,
        "ttl_seconds": max(1, int(ttl_seconds)),
        "refreshed": bool(refresh),
        "providers_checked": len(rows),
        "cache_hits": cache_hits,
        "probed_live": probed_live,
        "total_discovered_models": _sum_row_int(rows, "discovered_count"),
        "total_cataloged_models": _sum_row_int(rows, "cataloged_count"),
        "total_retired_models": _sum_row_int(rows, "retired_count"),
        "total_deferred_non_chat_models": _sum_row_int(rows, "deferred_non_chat_count"),
        "total_watchlisted_or_excluded_models": _sum_row_int(rows, "watchlisted_or_excluded_count"),
        "total_already_evaluated_models": _sum_row_int(rows, "already_evaluated_count"),
        "total_untested_chat_candidates": _sum_row_int(rows, "untested_chat_count"),
        "total_new_models": _sum_row_int(rows, "new_count"),
        "total_reappeared_retired": _sum_row_int(rows, "reappeared_retired_count"),
        "reappeared_retired_models": reappeared_rows,
        "partial_listings_rejected": _sum_row_int(rows, "partial_listing_rejected"),
        "providers": list(rows),
        "catalogs_mutated": False,
    }
    return dict(redact_payload_values(report, redact_pii=True))


def discover_cloud_provider_models(  # noqa: PLR0913
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    *,
    slot_diagnostics: Sequence[Mapping[str, Any]] | None = None,
    secret_resolver: SecretResolver | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    onboarding_profiles_map: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    retired_models_path: Path | str | None = None,
    workspace_root: Path | None = None,
    cache_path: Path | str | None = None,
    refresh: bool = False,
    ttl_seconds: int = DEFAULT_PROVIDER_CACHE_TTL_SECONDS,
    sample_limit: int = DEFAULT_SAMPLE_NEW_MODELS,
    probe_transport: HttpProbeCallable | None = None,
    clock: Callable[[], float] | None = None,
    timeout_seconds: int = DEFAULT_CLOUD_PROBE_TIMEOUT_SECONDS,
    environment: str = "local",
    preferred_secret_backend: str | None = None,
    watchlist_path: Path | str | None = None,
    explore_state_path: Path | str | None = None,
    analytics_db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Discover cloud upstream models partitioned cleanly across mutually exclusive buckets."""
    root = workspace_root or Path(".")
    resolved_cache = resolve_provider_cache_path(cache_path, workspace_root=root)
    retired = (
        Path(retired_models_path)
        if retired_models_path
        else (root / "catalogs" / "models_retired.json")
    )
    entries = _normalize_model_entries(models_catalog)
    cataloged_map, retired_map = collect_cataloged_and_retired(
        entries, onboarding_profiles_map, retired
    )
    wl_excl = load_watchlisted_and_excluded_keys(
        root, watchlist_path=watchlist_path, explore_state_path=explore_state_path
    )
    evaluated = load_warehouse_evaluated_keys(root, analytics_db_path=analytics_db_path)
    cat_dir = root / "catalogs"
    cache_doc = load_provider_models_cache(resolved_cache)
    cached_providers = dict(cache_doc.get("providers") or {})
    probe_ctx: dict[str, Any] = {
        "refresh": refresh,
        "now_epoch": float((clock or time.time)()),
        "ttl_seconds": ttl_seconds,
        "resolver": secret_resolver
        or build_default_secret_resolver_registry(secrets_catalog=secrets_catalog),
        "adapter": GenericCatalogModelAdapter.for_catalog_models(
            models_catalog, http_probe=probe_transport
        ),
        "catalog_backends": active_backend_ids(secrets_catalog),
        "timeout_seconds": timeout_seconds,
        "environment": environment,
        "probe_transport": probe_transport,
        "preferred_secret_backend": preferred_secret_backend,
    }
    rows, cache_hits, probed_live, mutated = [], 0, 0, False
    for target in select_active_cloud_providers(entries, slot_diagnostics):
        resolved = _resolve_provider_entry(target, cached_providers, probe_ctx)
        if resolved is None:
            continue
        entry_data, source, partial_rejected, partial_note, did_mutate = resolved
        cache_hits, probed_live = (
            cache_hits + int(source == "cache"),
            probed_live + int(source != "cache"),
        )
        mutated = mutated or did_mutate
        prov = target[0]
        cat_set, ret_set = cataloged_map.get(prov, set()), retired_map.get(prov, set())
        rows.append(
            build_provider_summary(
                prov,
                entry_data,
                source=source,
                accounted=cat_set | ret_set,
                cataloged=cat_set,
                retired=ret_set,
                watchlisted_or_excluded=wl_excl,
                evaluated=evaluated,
                catalogs_dir=cat_dir if cat_dir.is_dir() else None,
                sample_limit=sample_limit,
                partial_rejected=partial_rejected,
                partial_note=partial_note,
            )
        )
    if mutated:
        cache_doc.update({"ttl_seconds": max(1, int(ttl_seconds)), "providers": cached_providers})
        save_provider_models_cache(resolved_cache, cache_doc)
    return _build_discovery_report(
        resolved_cache,
        rows,
        ttl_seconds=ttl_seconds,
        refresh=refresh,
        counts=(cache_hits, probed_live),
    )


def maybe_discover_cloud_models(
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    *,
    slot_diagnostics: Sequence[Mapping[str, Any]] | None,
    opts: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Run cloud ``/models`` discovery on live CLI runs or when explicitly opted in for tests."""
    if opts.get("discover_cloud_models") is False:
        return None
    explicit = any(
        opts.get(k) not in {None, False}
        for k in (
            "discover_cloud_models",
            "refresh_models",
            "provider_cache_path",
            "cloud_probe_transport",
        )
    )
    if "unittest" in sys.modules and not explicit:
        return None
    return discover_cloud_provider_models(
        models_catalog,
        slot_diagnostics=slot_diagnostics,
        secret_resolver=opts.get("secret_resolver"),
        secrets_catalog=opts.get("secrets_catalog"),
        workspace_root=opts.get("workspace_root"),
        cache_path=opts.get("provider_cache_path"),
        refresh=bool(opts.get("refresh_models", False)),
        probe_transport=opts.get("cloud_probe_transport"),
        clock=opts.get("clock"),
        environment=str(opts.get("environment") or "local"),
        preferred_secret_backend=opts.get("preferred_secret_backend"),
        watchlist_path=opts.get("watchlist_path"),
        explore_state_path=opts.get("explore_state_path"),
        analytics_db_path=opts.get("analytics_db_path"),
    )


__all__ = [
    "DEFAULT_CLOUD_PROBE_TIMEOUT_SECONDS",
    "DEFAULT_PROVIDER_CACHE_TTL_SECONDS",
    "DEFAULT_PROVIDER_MODELS_CACHE_PATH",
    "DEFAULT_SAMPLE_NEW_MODELS",
    "PROVIDER_MODELS_CACHE_ENV",
    "discover_cloud_provider_models",
    "format_provider_discovery_line",
    "load_provider_models_cache",
    "maybe_discover_cloud_models",
    "save_provider_models_cache",
]
