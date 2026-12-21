"""24-hour TTL cloud provider ``/models`` discovery probing and catalog diffing."""

from __future__ import annotations

import json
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
    format_provider_discovery_line,
    is_cache_entry_fresh,
    load_provider_models_cache,
    norm_model_key,
    resolve_provider_cache_path,
    save_provider_models_cache,
)
from .slots import _normalize_model_entries, _slot_default_upstream_model, is_paused_slot

DEFAULT_SAMPLE_NEW_MODELS = 5
DEFAULT_CLOUD_PROBE_TIMEOUT_SECONDS = 5


def _read_retired_by_provider(retired_path: Path) -> dict[str, set[str]]:
    if not retired_path.is_file():
        return {}
    try:
        raw = json.loads(retired_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    rows = raw.get("retired_models") if isinstance(raw, Mapping) else None
    out: dict[str, set[str]] = {}
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, Mapping):
            prov = str(row.get("provider") or "").strip()
            up = str(row.get("upstream_model") or "").strip()
            if prov and up:
                out.setdefault(prov, set()).add(norm_model_key(up))
    return out


def _collect_accounted_by_provider(
    entries: Sequence[Mapping[str, Any]],
    profiles_map: Mapping[tuple[str, str], Mapping[str, Any]] | None,
    retired_path: Path,
) -> dict[str, set[str]]:
    accounted = _read_retired_by_provider(retired_path)
    for entry in entries:
        prov = str(entry.get("provider") or "").strip()
        up = _slot_default_upstream_model(entry, profiles_map) if prov else None
        if prov and up:
            accounted.setdefault(prov, set()).add(norm_model_key(up))
    return accounted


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
        health_paths=("/models", "/v1/models"),
        timeout_seconds=max(1, int(timeout_seconds)),
    )
    raw_models = result.get("discovered_models") if isinstance(result, Mapping) else None
    models = (
        list(dict.fromkeys(str(m).strip() for m in raw_models if str(m).strip()))
        if isinstance(raw_models, list)
        else []
    )
    return {
        "endpoint_url": endpoint,
        "fetched_at_utc": datetime.fromtimestamp(now_epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "fetched_epoch": round(now_epoch, 3),
        "reachable": bool(result.get("reachable")),
        "status_code": result.get("status_code"),
        "discovered_models": models,
        "error": result.get("error"),
    }


def _build_provider_summary(
    provider: str, entry: Mapping[str, Any], *, source: str, accounted: set[str], sample_limit: int
) -> dict[str, Any]:
    raw = entry.get("discovered_models")
    discovered = [str(m).strip() for m in raw if str(m).strip()] if isinstance(raw, list) else []
    new_models = [mid for mid in discovered if norm_model_key(mid) not in accounted]
    return {
        "provider": provider,
        "source": source,
        "reachable": bool(entry.get("reachable")),
        "discovered_count": len(discovered),
        "new_count": len(new_models),
        "sample_new_models": new_models[: max(1, int(sample_limit))],
        "fetched_at_utc": entry.get("fetched_at_utc"),
    }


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
    accounted_map = _collect_accounted_by_provider(entries, onboarding_profiles_map, retired)
    cache_doc = load_provider_models_cache(resolved_cache)
    cached_providers = dict(cache_doc.get("providers") or {})
    now_epoch = float((clock or time.time)())
    resolver = secret_resolver or build_default_secret_resolver_registry(
        secrets_catalog=secrets_catalog
    )
    adapter = GenericCatalogModelAdapter.for_catalog_models(
        models_catalog, http_probe=probe_transport
    )
    catalog_backends = _active_backend_ids(secrets_catalog)
    rows: list[dict[str, Any]] = []
    cache_hits, probed_live, mutated = 0, 0, False
    for prov, ep, slot, backend in _select_active_cloud_providers(entries, slot_diagnostics):
        existing = cached_providers.get(prov)
        if (
            not refresh
            and isinstance(existing, Mapping)
            and is_cache_entry_fresh(
                existing, endpoint=ep, now_epoch=now_epoch, ttl_seconds=ttl_seconds
            )
        ):
            cache_hits += 1
            entry_data: Mapping[str, Any] = existing
            source = "cache"
        else:
            ready, eff_b = _resolve_secret_for_slot(
                slot, resolver, backend, environment, catalog_backends
            )
            if not ready:
                continue
            probed_live += 1
            fresh = _probe_cloud_provider(
                adapter,
                slot,
                secret_resolver=resolver,
                backend=eff_b,
                environment=environment,
                timeout_seconds=timeout_seconds,
                now_epoch=now_epoch,
                endpoint=ep,
            )
            cached_providers[prov], mutated = fresh, True
            entry_data, source = fresh, "live"
        rows.append(
            _build_provider_summary(
                prov,
                entry_data,
                source=source,
                accounted=accounted_map.get(prov, set()),
                sample_limit=sample_limit,
            )
        )
    if mutated:
        cache_doc["ttl_seconds"] = max(1, int(ttl_seconds))
        cache_doc["providers"] = cached_providers
        save_provider_models_cache(resolved_cache, cache_doc)
    report: dict[str, Any] = {
        "cache_path": resolved_cache.as_posix() if resolved_cache is not None else None,
        "ttl_seconds": max(1, int(ttl_seconds)),
        "refreshed": bool(refresh),
        "providers_checked": len(rows),
        "cache_hits": cache_hits,
        "probed_live": probed_live,
        "total_new_models": sum(int(r["new_count"]) for r in rows),
        "providers": rows,
        "catalogs_mutated": False,
    }
    return dict(redact_payload_values(report, redact_pii=True))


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
