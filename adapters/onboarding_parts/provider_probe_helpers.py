"""Provider slot selection and secret-resolution helpers for cloud ``/models`` probing."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.contracts import SecretResolver, parse_secret_ref
from adapters.transport import is_valid_http_endpoint
from adapters.transport_parts.endpoint_vars import (
    extract_endpoint_var_names,
    normalize_endpoint_secret_vars,
)

from .provider_cache import norm_model_key, read_retired_by_provider
from .slots import _slot_default_upstream_model, is_paused_slot


def collect_accounted_and_retired(
    entries: Sequence[Mapping[str, Any]],
    profiles_map: Mapping[tuple[str, str], Mapping[str, Any]] | None,
    retired_path: Path,
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Collect normalized accounted and retired upstream model IDs per provider."""
    retired = read_retired_by_provider(retired_path)
    accounted: dict[str, set[str]] = {p: set(ids) for p, ids in retired.items()}
    for entry in entries:
        prov = str(entry.get("provider") or "").strip()
        up = _slot_default_upstream_model(entry, profiles_map) if prov else None
        if prov and up:
            accounted.setdefault(prov, set()).add(norm_model_key(up))
    return accounted, retired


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


def slot_health_paths(slot: Mapping[str, Any]) -> tuple[str, ...]:
    """Return catalog-declared ``health_paths`` or standard ``/models`` probe paths."""
    raw = slot.get("health_paths")
    if isinstance(raw, Sequence) and not isinstance(raw, str | bytes):
        paths = tuple(str(p).strip() for p in raw if isinstance(p, str) and p.strip())
        if paths:
            return paths
    return ("/models", "/v1/models")


__all__ = [
    "active_backend_ids",
    "collect_accounted_and_retired",
    "resolve_secret_for_slot",
    "rewrite_secret_backend",
    "select_active_cloud_providers",
    "slot_health_paths",
]
