"""24-hour TTL cloud provider ``/models`` discovery probing and catalog diffing."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.contracts import SecretResolver, parse_secret_ref
from adapters.secrets import build_default_secret_resolver_registry
from adapters.transport import GenericCatalogModelAdapter, HttpProbeCallable, is_valid_http_endpoint
from mprovenAI.harness.runtime_policy import redact_payload_values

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
    norm_model_key,
    provider_cache_key,
    read_retired_by_provider,
    resolve_provider_cache_path,
    save_provider_models_cache,
)
from .slots import _normalize_model_entries, _slot_default_upstream_model, is_paused_slot

DEFAULT_SAMPLE_NEW_MODELS = 5
DEFAULT_CLOUD_PROBE_TIMEOUT_SECONDS = 5  # safety-invariant: bounded cloud listing probe timeout


def _collect_accounted_and_retired(
    entries: Sequence[Mapping[str, Any]],
    profiles_map: Mapping[tuple[str, str], Mapping[str, Any]] | None,
    retired_path: Path,
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    retired = read_retired_by_provider(retired_path)
    accounted: dict[str, set[str]] = {p: set(ids) for p, ids in retired.items()}
    for entry in entries:
        prov = str(entry.get("provider") or "").strip()
        up = _slot_default_upstream_model(entry, profiles_map) if prov else None
        if prov and up:
            accounted.setdefault(prov, set()).add(norm_model_key(up))
    return accounted, retired


def _rewrite_secret_backend(secret_ref: str | None, backend: str | None) -> str | None:
    if not secret_ref or not backend:
        return secret_ref
    try:
        parsed = parse_secret_ref(secret_ref)
    except ValueError:
        return secret_ref
    return f"secret://{backend}/{parsed.scope}/{parsed.key_name}"


def _diag_backend_if_healthy(
    mid: str, diag_by_id: Mapping[str, Mapping[str, Any]]
) -> tuple[bool, str | None]:
    if not diag_by_id:
        return True, None
    diag = diag_by_id.get(mid)
    if not diag or diag.get("health_status") != "healthy":
        return False, None
    raw_b = diag.get("resolved_secret_backend")
    return True, (str(raw_b).strip() if isinstance(raw_b, str) and raw_b.strip() else None)


def _select_active_cloud_providers(
    entries: Sequence[Mapping[str, Any]],
    slot_diagnostics: Sequence[Mapping[str, Any]] | None,
) -> list[tuple[str, str, Mapping[str, Any], str | None]]:
    diag_by_id = {
        mid: item
        for item in (slot_diagnostics or ())
        if isinstance(item, Mapping) and (mid := str(item.get("model_id") or "").strip())
    }
    selected: dict[tuple[str, str], tuple[str, str, Mapping[str, Any], str | None]] = {}
    for entry in entries:
        if is_paused_slot(entry) or str(entry.get("privacy_tier") or "").strip() == "local_only":
            continue
        prov = str(entry.get("provider") or "").strip()
        ep = str(entry.get("endpoint_url") or "").strip().rstrip("/")
        if not prov or not is_valid_http_endpoint(ep):
            continue
        ok, backend = _diag_backend_if_healthy(str(entry.get("model_id") or "").strip(), diag_by_id)
        if ok and (prov, ep) not in selected:
            selected[(prov, ep)] = (prov, ep, entry, backend)
    return [selected[k] for k in sorted(selected)]


def _active_backend_ids(secrets_catalog: Mapping[str, Any] | None) -> list[str]:
    raw = secrets_catalog.get("adapters") if isinstance(secrets_catalog, Mapping) else None
    if not isinstance(raw, list):
        return []
    ordered = sorted(
        (a for a in raw if isinstance(a, Mapping) and a.get("status") == "active"),
        key=lambda a: int(a.get("preference_rank") or 99),
    )
    return [str(a["id"]).strip() for a in ordered if str(a.get("id") or "").strip()]


def _resolve_secret_for_slot(
    slot: Mapping[str, Any],
    resolver: SecretResolver | None,
    backend: str | None,
    environment: str,
    catalog_backends: Sequence[str],
) -> tuple[bool, str | None]:
    raw_ref = str(slot.get("secret_ref") or "").strip() or None
    if raw_ref is None:
        return True, None
    if resolver is None:
        return False, None
    try:
        parsed = parse_secret_ref(raw_ref)
    except ValueError:
        return False, None
    cands = [backend] if backend else [parsed.adapter_id, *catalog_backends]
    for cand in dict.fromkeys(cands):
        ref = _rewrite_secret_backend(raw_ref, cand)
        if not ref:
            continue
        try:
            resolver.resolve(ref, environment=environment)
            return True, cand
        except (KeyError, PermissionError, ValueError, RuntimeError, OSError):
            continue
    return False, None


def _slot_health_paths(slot: Mapping[str, Any]) -> tuple[str, ...]:
    raw = slot.get("health_paths")
    if isinstance(raw, Sequence) and not isinstance(raw, str | bytes):
        paths = tuple(str(p).strip() for p in raw if isinstance(p, str) and p.strip())
        if paths:
            return paths
    return ("/models", "/v1/models")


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
) -> dict[str, Any]:
    raw_ref = str(slot.get("secret_ref") or "").strip() or None
    result = adapter.probe_endpoint_reachability(
        slot,
        secret_resolver=secret_resolver,
        environment=environment,
        secret_ref_override=_rewrite_secret_backend(raw_ref, backend),
        health_paths=_slot_health_paths(slot),
        timeout_seconds=max(1, int(timeout_seconds)),
    )
    raw_models = result.get("discovered_models") if isinstance(result, Mapping) else None
    models = (
        list(dict.fromkeys(str(m).strip() for m in raw_models if str(m).strip()))
        if isinstance(raw_models, list)
        else []
    )
    return {
        "provider": str(slot.get("provider") or "").strip(),
        "endpoint_url": endpoint,
        "fetched_at_utc": datetime.fromtimestamp(now_epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "fetched_epoch": round(now_epoch, 3),
        "reachable": bool(result.get("reachable")),
        "status_code": result.get("status_code"),
        "discovered_models": models,
        "error": result.get("error"),
    }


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
    ready, eff_b = _resolve_secret_for_slot(
        slot, ctx["resolver"], backend, ctx["environment"], ctx["catalog_backends"]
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
        "total_new_models": sum(int(r["new_count"]) for r in rows),
        "total_reappeared_retired": sum(int(r["reappeared_retired_count"]) for r in rows),
        "reappeared_retired_models": reappeared_rows,
        "partial_listings_rejected": sum(
            int(bool(r.get("partial_listing_rejected"))) for r in rows
        ),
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
) -> dict[str, Any]:
    """Discover new unaccounted cloud upstream models using a redacted 24h TTL cache."""
    root = workspace_root or Path(".")
    resolved_cache = resolve_provider_cache_path(cache_path, workspace_root=root)
    retired = (
        Path(retired_models_path)
        if retired_models_path
        else (root / "catalogs" / "models_retired.json")
    )
    entries = _normalize_model_entries(models_catalog)
    accounted_map, retired_map = _collect_accounted_and_retired(
        entries, onboarding_profiles_map, retired
    )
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
        "catalog_backends": _active_backend_ids(secrets_catalog),
        "timeout_seconds": timeout_seconds,
        "environment": environment,
    }
    rows: list[dict[str, Any]] = []
    cache_hits, probed_live, mutated = 0, 0, False
    for target in _select_active_cloud_providers(entries, slot_diagnostics):
        resolved = _resolve_provider_entry(target, cached_providers, probe_ctx)
        if resolved is None:
            continue
        entry_data, source, partial_rejected, partial_note, did_mutate = resolved
        cache_hits += int(source == "cache")
        probed_live += int(source != "cache")
        mutated = mutated or did_mutate
        prov = target[0]
        rows.append(
            build_provider_summary(
                prov,
                entry_data,
                source=source,
                accounted=accounted_map.get(prov, set()),
                retired=retired_map.get(prov, set()),
                sample_limit=sample_limit,
                partial_rejected=partial_rejected,
                partial_note=partial_note,
            )
        )
    if mutated:
        cache_doc["ttl_seconds"] = max(1, int(ttl_seconds))
        cache_doc["providers"] = cached_providers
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
    keys = (
        "discover_cloud_models",
        "refresh_models",
        "provider_cache_path",
        "cloud_probe_transport",
    )
    explicit = any(opts.get(k) not in {None, False} for k in keys)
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
