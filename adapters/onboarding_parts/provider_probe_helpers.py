"""Provider slot selection and secret-resolution helpers for cloud ``/models`` probing."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.contracts import SecretResolver, parse_secret_ref
from adapters.transport import is_valid_http_endpoint
from adapters.transport_parts.endpoint_vars import (
    extract_endpoint_var_names,
    normalize_endpoint_secret_vars,
)

from .model_watchlist import (
    active_watchlist_keys,
    load_model_watchlist,
    resolve_model_watchlist_path,
)
from .provider_cache import norm_model_key, read_retired_by_provider
from .slots import _slot_default_upstream_model, is_paused_slot


def collect_cataloged_and_retired(
    entries: Sequence[Mapping[str, Any]],
    profiles_map: Mapping[tuple[str, str], Mapping[str, Any]] | None,
    retired_path: Path,
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Collect normalized cataloged (excluding retired) and retired upstream IDs per provider."""
    retired = read_retired_by_provider(retired_path)
    cataloged: dict[str, set[str]] = {}
    for entry in entries:
        prov = str(entry.get("provider") or "").strip()
        up = _slot_default_upstream_model(entry, profiles_map) if prov else None
        if prov and up:
            cataloged.setdefault(prov, set()).add(norm_model_key(up))
    return cataloged, retired


def collect_accounted_and_retired(
    entries: Sequence[Mapping[str, Any]],
    profiles_map: Mapping[tuple[str, str], Mapping[str, Any]] | None,
    retired_path: Path,
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Collect normalized accounted (cataloged + retired) and retired upstream IDs per provider."""
    cataloged, retired = collect_cataloged_and_retired(entries, profiles_map, retired_path)
    accounted: dict[str, set[str]] = {p: set(ids) for p, ids in retired.items()}
    for prov, ids in cataloged.items():
        accounted.setdefault(prov, set()).update(ids)
    return accounted, retired


def load_watchlisted_and_excluded_keys(
    workspace_root: Path,
    *,
    watchlist_path: Path | str | None = None,
    explore_state_path: Path | str | None = None,
) -> set[tuple[str, str]]:
    """Read outage watchlist and runtime exclusions read-only as ``(provider_lower, model_key)``."""
    from adapters.eval_parts.faults import runtime_exclusions as _rt_excl  # noqa: PLC0415
    from adapters.eval_parts.scheduling.explore_state import (  # noqa: PLC0415
        load_explore_state,
        resolve_explore_state_path,
    )

    out: set[tuple[str, str]] = set()
    wl_path = resolve_model_watchlist_path(watchlist_path, workspace_root=workspace_root)
    for prov, up in active_watchlist_keys(load_model_watchlist(wl_path)):
        out.add((prov.strip().lower(), norm_model_key(up)))
    es_path = resolve_explore_state_path(explore_state_path, workspace_root=workspace_root)
    for prov, up in _rt_excl.active_runtime_exclusion_keys(load_explore_state(es_path)):
        out.add((prov.strip().lower(), norm_model_key(up)))
    return out


def load_warehouse_evaluated_keys(
    workspace_root: Path,
    *,
    analytics_db_path: Path | str | None = None,
) -> set[tuple[str, str]]:
    """Read evaluated ``(provider_lower, model_key)`` pairs read-only from eval warehouse."""
    from .model_onboard_warehouse import resolve_onboard_warehouse_path  # noqa: PLC0415

    db_path = resolve_onboard_warehouse_path(workspace_root, analytics_db_path)
    if db_path is None:
        return set()
    try:
        conn = sqlite3.connect(f"file:{db_path.resolve().as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        return set()
    out: set[tuple[str, str]] = set()
    try:
        for sql in (
            "SELECT provider, upstream_model FROM v_model_behavior_dossier WHERE trial_count > 0",
            "SELECT provider, upstream_model FROM dim_models",
        ):
            try:
                rows = conn.execute(sql).fetchall()
                for prov, up in rows:
                    p_key, u_key = str(prov or "").strip().lower(), norm_model_key(str(up or ""))
                    if p_key and p_key != "unspecified" and u_key:
                        out.add((p_key, u_key))
                break
            except sqlite3.Error:
                continue
    finally:
        conn.close()
    return out


def rewrite_secret_backend(secret_ref: str | None, backend: str | None) -> str | None:
    """Rewrite the adapter segment of a ``secret://`` URI when ``backend`` is supplied."""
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


def select_active_cloud_providers(
    entries: Sequence[Mapping[str, Any]],
    slot_diagnostics: Sequence[Mapping[str, Any]] | None,
) -> list[tuple[str, str, Mapping[str, Any], str | None]]:
    """Select active non-paused cloud ``(provider, endpoint, slot, backend)`` probe targets."""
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


def active_backend_ids(secrets_catalog: Mapping[str, Any] | None) -> list[str]:
    """Return active secret backend IDs ordered by declarative ``preference_rank``."""
    raw = secrets_catalog.get("adapters") if isinstance(secrets_catalog, Mapping) else None
    if not isinstance(raw, list):
        return []
    ordered = sorted(
        (a for a in raw if isinstance(a, Mapping) and a.get("status") == "active"),
        key=lambda a: int(a.get("preference_rank") or 99),
    )
    return [str(a["id"]).strip() for a in ordered if str(a.get("id") or "").strip()]


def _resolve_one_ref(
    raw_ref: str,
    resolver: SecretResolver,
    backend: str | None,
    environment: str,
    catalog_backends: Sequence[str],
) -> tuple[bool, str | None]:
    try:
        parsed = parse_secret_ref(raw_ref)
    except ValueError:
        return False, None
    cands = [backend] if backend else [parsed.adapter_id, *catalog_backends]
    for cand in dict.fromkeys(cands):
        ref = rewrite_secret_backend(raw_ref, cand)
        if not ref:
            continue
        try:
            resolver.resolve(ref, environment=environment)
            return True, cand
        except (KeyError, PermissionError, ValueError, RuntimeError, OSError):
            continue
    return False, None


def resolve_secret_for_slot(
    slot: Mapping[str, Any],
    resolver: SecretResolver | None,
    backend: str | None,
    environment: str,
    catalog_backends: Sequence[str],
) -> tuple[bool, str | None]:
    """Resolve an active secret backend for ``secret_ref`` and ``endpoint_secret_vars``."""
    raw_ref = str(slot.get("secret_ref") or "").strip() or None
    ep = str(slot.get("endpoint_url") or "").strip()
    discovery_url = str(slot.get("models_discovery_url") or "").strip()
    placeholders = tuple(
        dict.fromkeys((*extract_endpoint_var_names(ep), *extract_endpoint_var_names(discovery_url)))
    )
    ep_vars = normalize_endpoint_secret_vars(slot.get("endpoint_secret_vars"))
    if any(name not in ep_vars for name in placeholders):
        return False, None
    if raw_ref is None and not ep_vars:
        return True, None
    if resolver is None:
        return False, None
    chosen_backend = backend
    if raw_ref is not None:
        ok, chosen_backend = _resolve_one_ref(
            raw_ref, resolver, chosen_backend, environment, catalog_backends
        )
        if not ok:
            return False, None
    for var_ref in ep_vars.values():
        ok, var_backend = _resolve_one_ref(
            var_ref, resolver, chosen_backend, environment, catalog_backends
        )
        if not ok:
            return False, None
        chosen_backend = chosen_backend or var_backend
    return True, chosen_backend


def resolve_probe_secret_ref_override(  # noqa: PLR0913
    slot: Mapping[str, Any],
    resolver: SecretResolver | None,
    *,
    resolved_backends: Mapping[str, str] | None = None,
    preferred_secret_backend: str | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    environment: str = "local",
) -> tuple[bool, str | None]:
    """Resolve and rewrite ``secret_ref`` by slot backend, preferred backend, then catalog."""
    from mprovenAI.harness.catalog_hygiene import load_catalog_payload  # noqa: PLC0415

    raw_ref = str(slot.get("secret_ref") or "").strip() or None
    if raw_ref is None and not slot.get("endpoint_secret_vars"):
        return True, None
    if secrets_catalog is not None:
        cat_backends = active_backend_ids(secrets_catalog)
    else:
        loaded, _err = load_catalog_payload(Path("catalogs/secrets.json"))
        cat_backends = active_backend_ids(loaded if isinstance(loaded, Mapping) else None)
    slot_id = str(slot.get("model_id") or "").strip()
    slot_b = str((resolved_backends or {}).get(slot_id) or "").strip() or None
    pref_b = str(preferred_secret_backend or "").strip() or None
    candidates: list[str | None] = []
    for cand in (slot_b, pref_b):
        if cand and cand not in candidates:
            candidates.append(cand)
    candidates.append(None)
    for backend in candidates:
        ok, chosen = resolve_secret_for_slot(slot, resolver, backend, environment, cat_backends)
        if ok:
            return True, (rewrite_secret_backend(raw_ref, chosen) if raw_ref else None)
    return False, None


def slot_health_paths(slot: Mapping[str, Any]) -> tuple[str, ...]:
    """Return catalog-declared ``health_paths`` or standard ``/models`` probe paths."""
    raw = slot.get("health_paths")
    if isinstance(raw, Sequence) and not isinstance(raw, str | bytes):
        paths = tuple(str(p).strip() for p in raw if isinstance(p, str) and p.strip())
        if paths:
            return paths
    return ("/models", "/v1/models")


def partition_discovered_models(  # noqa: PLR0913
    provider: str,
    discovered: Sequence[str],
    meta_map: Mapping[str, Any],
    *,
    cataloged: set[str],
    retired: set[str],
    watchlisted_or_excluded: set[tuple[str, str]],
    evaluated: set[tuple[str, str]],
    catalogs_dir: Path | None,
) -> dict[str, list[str]]:
    """Partition discovered upstream IDs into mutually exclusive accounting buckets."""
    from adapters.eval_parts.execution.modality import classify_model_modality  # noqa: PLC0415

    prov_l = provider.strip().lower()
    buckets: dict[str, list[str]] = {
        "cataloged": [],
        "retired": [],
        "deferred_non_chat": [],
        "watchlisted_or_excluded": [],
        "already_evaluated": [],
        "untested_chat_candidates": [],
    }
    for mid in discovered:
        key = norm_model_key(mid)
        if key in cataloged:
            buckets["cataloged"].append(mid)
        elif key in retired:
            buckets["retired"].append(mid)
        else:
            raw_meta = meta_map.get(mid.lower()) or meta_map.get(mid)
            mod = classify_model_modality(
                mid,
                provider,
                model_metadata=raw_meta if isinstance(raw_meta, Mapping) else None,
                catalogs_dir=catalogs_dir,
            )
            if mod != "chat":
                buckets["deferred_non_chat"].append(mid)
            elif (prov_l, key) in watchlisted_or_excluded:
                buckets["watchlisted_or_excluded"].append(mid)
            elif (prov_l, key) in evaluated:
                buckets["already_evaluated"].append(mid)
            else:
                buckets["untested_chat_candidates"].append(mid)
    return buckets


__all__ = [
    "active_backend_ids",
    "collect_accounted_and_retired",
    "collect_cataloged_and_retired",
    "load_warehouse_evaluated_keys",
    "load_watchlisted_and_excluded_keys",
    "partition_discovered_models",
    "resolve_probe_secret_ref_override",
    "resolve_secret_for_slot",
    "rewrite_secret_backend",
    "select_active_cloud_providers",
    "slot_health_paths",
]
