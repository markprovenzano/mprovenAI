"""Model-slot filtering and effective profile resolution for guided onboarding."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib import parse as urllib_parse

from adapters.transport_parts.endpoint_vars import propagate_secret_ref_override_backend

from .namespace import live_onboarding

LOCAL_ENDPOINT_ENV = "MPROVENAI_LOCAL_ENDPOINT"
LOCAL_MODEL_ENV = "MPROVENAI_LOCAL_MODEL"
_LATEST_SUFFIX = ":latest"


def _candidate_local_tags(req: str) -> list[str]:
    """Return ordered exact and ``:latest``-normalized candidate model tags."""
    if ":" not in req:
        return [req, f"{req}{_LATEST_SUFFIX}"]
    if req.lower().endswith(_LATEST_SUFFIX):
        return [req, req[: -len(_LATEST_SUFFIX)]]
    return [req]


def _clean_discovered_tags(discovered_models: Sequence[str] | None) -> list[str]:
    if not discovered_models:
        return []
    return [str(item).strip() for item in discovered_models if str(item).strip()]


def match_local_model_tag(
    requested: str | None,
    discovered_models: Sequence[str] | None,
) -> str | None:
    """Resolve ``requested`` against ``discovered_models``, handling ``:latest`` tag differences."""
    req = requested.strip() if isinstance(requested, str) else ""
    tags = _clean_discovered_tags(discovered_models)
    if not req or not tags:
        return None
    candidates = _candidate_local_tags(req)
    for cand in candidates:
        if cand in tags:
            return cand
    lower_map = {tag.lower(): tag for tag in tags}
    for cand in candidates:
        if cand.lower() in lower_map:
            return lower_map[cand.lower()]
    return None


def resolve_local_env_overrides(
    env_getter: Callable[[str], str | None] | None = None,
) -> tuple[str | None, str | None]:
    """Read vendor-neutral local OpenAI-compatible endpoint and model env overrides."""
    getter = env_getter or os.environ.get
    endpoint = normalize_host_endpoint(getter(LOCAL_ENDPOINT_ENV))
    raw_model = getter(LOCAL_MODEL_ENV)
    model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None
    return endpoint, model


def catalog_local_probe_endpoints(
    slots: Sequence[Mapping[str, Any]],
    profiles_map: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
) -> list[str]:
    """Collect normalized cataloged ``probe_endpoints`` across local onboarding profiles."""
    out: list[str] = []
    for entry in slots:
        profile = _slot_onboarding_profile(entry, profiles_map)
        raw = profile.get("probe_endpoints")
        if isinstance(raw, Sequence) and not isinstance(raw, str | bytes):
            for item in raw:
                if norm := normalize_host_endpoint(str(item)):
                    out.append(norm)
    return list(dict.fromkeys(out))


def candidate_local_endpoints(
    adapter_type: str,
    configured: str,
    ollama_host: str | None,
    local_endpoint: str | None = None,
    extra_endpoints: Sequence[str] = (),
) -> list[str]:
    """Build ordered loopback candidate URLs honoring env overrides and catalog endpoints."""
    cfg, out = normalize_host_endpoint(configured), []
    if local_endpoint:
        bases: list[str | None] = [local_endpoint]
    else:
        ollama_ovr = ollama_host if adapter_type == "ollama" else None
        bases = [ollama_ovr, cfg, *(normalize_host_endpoint(ep) for ep in extra_endpoints)]
    for base in (x for x in bases if x):
        out.append(base)
        parsed = urllib_parse.urlsplit(base)
        if (parsed.hostname or "").lower() == "localhost":
            netloc = f"127.0.0.1:{parsed.port}" if parsed.port is not None else "127.0.0.1"
            out.append(
                urllib_parse.urlunsplit((parsed.scheme, netloc, parsed.path.rstrip("/"), "", ""))
            )
    return list(dict.fromkeys(out))


def normalize_host_endpoint(raw: str | None) -> str | None:
    """Normalize a local runtime host or URL into a canonical HTTP(S) base URL."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    p = urllib_parse.urlsplit(raw.strip() if "://" in raw else f"http://{raw.strip()}")
    if p.scheme.lower() not in {"http", "https"} or not p.hostname:
        return None
    host = "127.0.0.1" if p.hostname in {"0.0.0.0", "::"} else p.hostname
    netloc = f"{host}:{p.port}" if p.port is not None else host
    return urllib_parse.urlunsplit((p.scheme.lower(), netloc, p.path.rstrip("/"), "", ""))


def is_paused_slot(entry: Mapping[str, Any]) -> bool:
    """Return True when a cataloged model slot is marked ``status='paused'``."""
    return str(entry.get("status", "")).strip() == "paused"


def group_active_local_slots(
    slots: Sequence[Mapping[str, Any]],
    overrides: Mapping[str, str],
) -> dict[tuple[str, str], list[Mapping[str, Any]]]:
    """Group non-paused local slots by ``(adapter_type, endpoint_url)`` for probing."""
    grouped: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for entry in slots:
        if is_paused_slot(entry):
            continue
        mid = str(entry.get("model_id", "")).strip()
        ep = str(overrides.get(mid) or entry.get("endpoint_url") or "").strip()
        grouped.setdefault((str(entry.get("adapter_type", "")).strip() or "local", ep), []).append(
            entry
        )
    return grouped


def _normalize_model_entries(
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
) -> list[Mapping[str, Any]]:
    """Normalize a models catalog root dict or sequence into a list of slot mappings."""
    raw = (
        models_catalog.get("models", [])
        if isinstance(models_catalog, Mapping)
        else list(models_catalog)
    )
    if not isinstance(raw, list):
        return []
    return [entry for entry in raw if isinstance(entry, Mapping) and entry.get("model_id")]


def _slot_capability_labels(
    entry: Mapping[str, Any],
    capabilities_map: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve declarative capability labels from inline entry or ``model_capabilities.json``."""
    inline = entry.get("capability_labels")
    if isinstance(inline, Mapping):
        return dict(inline)
    model_id = str(entry.get("model_id", "")).strip()
    if capabilities_map and model_id in capabilities_map:
        return dict(capabilities_map[model_id])
    return {}


def _slot_onboarding_profile(
    entry: Mapping[str, Any],
    profiles_map: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
) -> Mapping[str, Any]:
    """Resolve centralized onboarding profile for ``entry`` with legacy inline fallback."""
    inline = entry.get("onboarding_profile")
    if isinstance(inline, Mapping):
        return inline
    model_id = str(entry.get("model_id", "")).strip()
    if profiles_map and ("models.json", model_id) in profiles_map:
        return profiles_map[("models.json", model_id)]
    return {}


def _slot_default_upstream_model(
    entry: Mapping[str, Any],
    profiles_map: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
) -> str | None:
    """Resolve the default upstream model identifier from the slot or centralized profile."""
    direct = entry.get("upstream_model")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    profile = _slot_onboarding_profile(entry, profiles_map)
    hint = profile.get("default_upstream_model")
    if isinstance(hint, str) and hint.strip():
        return hint.strip()
    return None


def _matches_slot_capability_filters(  # noqa: PLR0913
    entry: Mapping[str, Any],
    *,
    label_map: Mapping[str, Any],
    workflow_role: str | None,
    runtime_class: str | None,
    provider_family: str | None,
    capability: str | None,
    delegation_tier: str | None,
) -> bool:
    """Return True when ``entry`` satisfies all non-None declarative capability filters."""
    if workflow_role is not None:
        roles = label_map.get("workflow_roles", [])
        if not isinstance(roles, list) or workflow_role not in roles:
            return False
    if runtime_class is not None and label_map.get("runtime_class") != runtime_class:
        return False
    if provider_family is not None and label_map.get("provider_family") != provider_family:
        return False
    if capability is not None:
        caps = entry.get("capabilities", [])
        if not isinstance(caps, list) or capability not in caps:
            return False
    return delegation_tier is None or entry.get("delegation_tier") == delegation_tier


def list_model_slots_by_capability(  # noqa: PLR0913
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    *,
    workflow_role: str | None = None,
    runtime_class: str | None = None,
    provider_family: str | None = None,
    capability: str | None = None,
    delegation_tier: str | None = None,
    model_capabilities: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Filter and summarize model slots using normalized ``model_capabilities.json`` and tags."""
    capabilities_map = live_onboarding("load_model_capabilities_map")(model_capabilities)
    profiles_map = live_onboarding("load_onboarding_profiles_map")(onboarding_profiles)
    matches: list[dict[str, Any]] = []
    for entry in _normalize_model_entries(models_catalog):
        labels = _slot_capability_labels(entry, capabilities_map)
        if not _matches_slot_capability_filters(
            entry,
            label_map=labels,
            workflow_role=workflow_role,
            runtime_class=runtime_class,
            provider_family=provider_family,
            capability=capability,
            delegation_tier=delegation_tier,
        ):
            continue
        matches.append(
            {
                "model_id": str(entry["model_id"]),
                "provider": str(entry.get("provider", "")),
                "adapter_type": str(entry.get("adapter_type", "")),
                "endpoint_url": entry.get("endpoint_url"),
                "default_upstream_model": _slot_default_upstream_model(entry, profiles_map),
                "secret_ref": entry.get("secret_ref"),
                "delegation_tier": entry.get("delegation_tier"),
                "capabilities": list(entry.get("capabilities", [])),
                "capability_labels": labels,
                "status": str(entry.get("status", "planned")),
                "description": str(entry.get("description", "")),
            }
        )
    return matches


def _merge_slot_headers(
    target: Mapping[str, Any],
    extra_headers: Mapping[str, str] | None,
) -> dict[str, str] | None:
    """Merge optional caller headers onto a slot's declared ``default_headers``."""
    if not isinstance(extra_headers, Mapping) or not extra_headers:
        return None
    raw_defaults = target.get("default_headers")
    merged = dict(raw_defaults) if isinstance(raw_defaults, Mapping) else {}
    for key, value in extra_headers.items():
        merged[str(key).strip()] = str(value).strip()
    return merged


def _apply_optional_slot_string(
    effective: dict[str, Any],
    key: str,
    value: str | None,
) -> None:
    """Assign a trimmed non-blank string override onto ``effective[key]``."""
    if isinstance(value, str) and value.strip():
        effective[key] = value.strip()


def _apply_optional_slot_int(effective: dict[str, Any], key: str, value: int | None) -> None:
    """Assign a positive integer override onto ``effective[key]``."""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        effective[key] = int(value)


def resolve_model_slot_profile(  # noqa: PLR0913
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    model_id: str,
    *,
    endpoint_url_override: str | None = None,
    upstream_model_override: str | None = None,
    secret_ref_override: str | None = None,
    max_output_tokens_override: int | None = None,
    timeout_seconds_override: int | None = None,
    extra_headers: Mapping[str, str] | None = None,
    user_agent: str | None = None,
    model_capabilities: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    discovered_models: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Return an effective copy of one catalog slot applying normalized defaults and overrides."""
    cleaned_id = model_id.strip()
    target = next(
        (
            entry
            for entry in _normalize_model_entries(models_catalog)
            if str(entry.get("model_id", "")).strip() == cleaned_id
        ),
        None,
    )
    if target is None:
        raise KeyError(f"model slot {cleaned_id!r} absent from models catalog")
    capabilities_map = live_onboarding("load_model_capabilities_map")(model_capabilities)
    profiles_map = live_onboarding("load_onboarding_profiles_map")(onboarding_profiles)
    effective = dict(target)
    is_local = str(target.get("privacy_tier", "")).strip() == "local_only"
    local_ep, local_model = resolve_local_env_overrides() if is_local else (None, None)
    _apply_optional_slot_string(effective, "endpoint_url", endpoint_url_override or local_ep)
    requested_model = (
        upstream_model_override or local_model or _slot_default_upstream_model(target, profiles_map)
    )
    if is_local and discovered_models:
        requested_model = (
            match_local_model_tag(requested_model, discovered_models) or requested_model
        )
    _apply_optional_slot_string(effective, "upstream_model", requested_model)
    propagate_secret_ref_override_backend(effective, secret_ref_override)
    _apply_optional_slot_string(effective, "secret_ref", secret_ref_override)
    _apply_optional_slot_string(effective, "user_agent", user_agent)
    _apply_optional_slot_int(effective, "max_output_tokens", max_output_tokens_override)
    _apply_optional_slot_int(effective, "timeout_seconds", timeout_seconds_override)
    merged_headers = _merge_slot_headers(target, extra_headers)
    if merged_headers is not None:
        effective["default_headers"] = merged_headers
    labels = _slot_capability_labels(target, capabilities_map)
    if labels:
        effective["capability_labels"] = labels
    return effective
