"""Catalog model-request construction and fallback-chain indexing."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from .namespace import live_contract
from .types import ModelAdapter, ModelInvocationRequest, _optional_clean_str


def _merge_header_layers(
    model_entry: Mapping[str, Any],
    extra_headers: Mapping[str, str] | None,
) -> dict[str, str] | None:
    """Merge catalog ``default_headers``/``user_agent`` with caller ``extra_headers``."""
    merged: dict[str, str] = {}
    keys_by_lower: dict[str, str] = {}

    def _put(raw_key: Any, raw_val: Any) -> None:
        key = _optional_clean_str(raw_key)
        val = _optional_clean_str(raw_val)
        if key is None or val is None:
            return
        lower = key.lower()
        prior = keys_by_lower.get(lower)
        if prior is not None and prior != key:
            merged.pop(prior, None)
        merged[key] = val
        keys_by_lower[lower] = key

    catalog_headers = model_entry.get("default_headers")
    if isinstance(catalog_headers, Mapping):
        for key, value in catalog_headers.items():
            _put(key, value)
    catalog_ua = _optional_clean_str(model_entry.get("user_agent"))
    if catalog_ua is not None:
        _put("User-Agent", catalog_ua)
    if isinstance(extra_headers, Mapping):
        for key, value in extra_headers.items():
            _put(key, value)
    return merged or None


def _optional_limit(value: Any) -> int | None:
    """Return a non-negative integer limit, preserving zero as unconstrained."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _should_rewrite_var_backend(
    var_backend: str, declared_backend: str | None, override_backend: str | None
) -> bool:
    """Return True when an explicit override backend should replace ``var_backend``.

    Entries following the declared backend move to the override. When the slot arrives
    pre-overwritten (declared equals override) or declares no ``secret_ref``, every entry
    on another backend moves too, so direct callers stay consistent with the override.
    """
    if override_backend is None or var_backend == override_backend:
        return False
    return declared_backend in (None, override_backend, var_backend)


def _resolve_endpoint_secret_vars(
    model_entry: Mapping[str, Any],
    *,
    declared_backend: str | None,
    override_backend: str | None,
) -> dict[str, str] | None:
    """Validate and optionally rewrite ``endpoint_secret_vars`` backend on override."""
    raw_ep_vars = model_entry.get("endpoint_secret_vars")
    if not isinstance(raw_ep_vars, Mapping):
        return None
    cleaned_vars: dict[str, str] = {}
    for var_name, var_ref in raw_ep_vars.items():
        clean_key = _optional_clean_str(var_name)
        clean_ref = _optional_clean_str(var_ref)
        if clean_key is None or clean_ref is None:
            continue
        parsed_var = live_contract("parse_secret_ref")(clean_ref)
        should_rewrite = _should_rewrite_var_backend(
            parsed_var.adapter_id, declared_backend, override_backend
        )
        cleaned_vars[clean_key] = (
            f"secret://{override_backend}/{parsed_var.scope}/{parsed_var.key_name}"
            if should_rewrite
            else clean_ref
        )
    return cleaned_vars or None


def _resolve_secret_and_endpoint_vars(
    model_entry: Mapping[str, Any],
    secret_ref_override: str | None,
) -> tuple[str | None, dict[str, str] | None]:
    """Validate ``secret_ref`` and ``endpoint_secret_vars`` applying optional backend overrides."""
    declared_ref = _optional_clean_str(model_entry.get("secret_ref"))
    explicit_ref = _optional_clean_str(secret_ref_override)
    secret_ref = explicit_ref or declared_ref
    override_backend: str | None = None
    if secret_ref is not None:
        parsed_eff = live_contract("parse_secret_ref")(secret_ref)
        if explicit_ref is not None:
            override_backend = parsed_eff.adapter_id
    declared_backend = (
        live_contract("parse_secret_ref")(declared_ref).adapter_id
        if declared_ref is not None
        else None
    )
    ep_vars = _resolve_endpoint_secret_vars(
        model_entry, declared_backend=declared_backend, override_backend=override_backend
    )
    return secret_ref, ep_vars


def build_model_request_from_catalog(  # noqa: PLR0913
    model_entry: Mapping[str, Any],
    projected_slice: Mapping[str, Any],
    *,
    output_schema: Mapping[str, Any] | None = None,
    environment: str = "local",
    upstream_model_override: str | None = None,
    endpoint_url_override: str | None = None,
    secret_ref_override: str | None = None,
    system_instruction: str | None = None,
    extra_headers: Mapping[str, str] | None = None,
) -> ModelInvocationRequest:
    """Construct a ``ModelInvocationRequest`` purely from a catalog slot and projected slice."""
    secret_ref, endpoint_secret_vars = _resolve_secret_and_endpoint_vars(
        model_entry, secret_ref_override
    )
    raw_stops = model_entry.get("stop_sequences", [])
    stops = tuple(str(item) for item in raw_stops) if isinstance(raw_stops, list) else ()
    endpoint = _optional_clean_str(endpoint_url_override) or _optional_clean_str(
        model_entry.get("endpoint_url")
    )
    base_upstream = _optional_clean_str(model_entry.get("upstream_model"))
    upstream = _optional_clean_str(upstream_model_override) or base_upstream
    merged_headers = _merge_header_layers(model_entry, extra_headers)
    prompt = json.dumps(dict(projected_slice), sort_keys=True)
    raw_qp = model_entry.get("quota_policy")
    daily_limit = (
        _optional_limit(raw_qp.get("daily_request_limit")) if isinstance(raw_qp, Mapping) else None
    )
    raw_qw = model_entry.get("quota_windows")
    quota_windows = (
        tuple(dict(w) for w in raw_qw if isinstance(w, Mapping))
        if isinstance(raw_qw, list)
        else None
    )
    return ModelInvocationRequest(
        model_id=str(model_entry["model_id"]),
        adapter_type=str(model_entry.get("adapter_type", "")),
        projected_slice=dict(projected_slice),
        projected_prompt=prompt,
        output_schema=output_schema,
        endpoint_url=endpoint,
        endpoint_secret_vars=endpoint_secret_vars,
        upstream_model=upstream,
        api_path=_optional_clean_str(model_entry.get("api_path")),
        auth_header=_optional_clean_str(model_entry.get("auth_header")),
        auth_scheme=_optional_clean_str(model_entry.get("auth_scheme")),
        extra_headers=merged_headers,
        system_instruction=_optional_clean_str(system_instruction),
        secret_ref=secret_ref,
        temperature=float(model_entry.get("temperature", 0.0)),
        top_p=float(model_entry.get("top_p", 1.0)),
        top_k=(
            raw_top_k
            if isinstance(raw_top_k := model_entry.get("top_k"), int)
            and not isinstance(raw_top_k, bool)
            and raw_top_k >= 1
            else None
        ),
        max_output_tokens=int(model_entry.get("max_output_tokens", 1024)),
        timeout_seconds=int(model_entry.get("timeout_seconds", 60)),
        stop_sequences=stops,
        cost_per_1m_input=float(model_entry.get("cost_per_1m_input", 0.0)),
        cost_per_1m_output=float(model_entry.get("cost_per_1m_output", 0.0)),
        environment=environment,
        provider=_optional_clean_str(model_entry.get("provider")) or "",
        rpm_limit=_optional_limit(model_entry.get("rpm_limit")),
        tpm_limit=_optional_limit(model_entry.get("tpm_limit")),
        daily_request_limit=daily_limit,
        quota_windows=quota_windows,
        quota_bucket_key=_optional_clean_str(model_entry.get("quota_bucket_key")),
        quota_pool_key=_optional_clean_str(model_entry.get("quota_pool_key")),
        base_upstream_model=base_upstream,
    )


def _index_models_catalog(
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
) -> dict[str, Mapping[str, Any]]:
    """Index model catalog entries by ``model_id`` from a list, catalog root dict, or mapping."""
    if isinstance(models_catalog, Mapping):
        raw_models = models_catalog.get("models")
        if isinstance(raw_models, list):
            return _index_models_catalog(raw_models)
        return {
            str(k).strip(): v
            for k, v in models_catalog.items()
            if str(k).strip() and isinstance(v, Mapping)
        }
    indexed: dict[str, Mapping[str, Any]] = {}
    for entry in models_catalog:
        if not isinstance(entry, Mapping):
            continue
        model_id = _optional_clean_str(entry.get("model_id"))
        if model_id is not None:
            indexed[model_id] = entry
    return indexed


def _apply_slot_overrides(
    model_entry: Mapping[str, Any],
    *,
    endpoint_override: str | None = None,
    upstream_override: str | None = None,
    secret_ref_override: str | None = None,
) -> dict[str, Any]:
    """Return a copy of ``model_entry`` applying optional user endpoint/model/secret overrides."""
    effective = dict(model_entry)
    clean_ep = _optional_clean_str(endpoint_override)
    if clean_ep is not None:
        effective["endpoint_url"] = clean_ep
    clean_up = _optional_clean_str(upstream_override)
    if clean_up is not None:
        effective["upstream_model"] = clean_up
    clean_sec = _optional_clean_str(secret_ref_override)
    if clean_sec is not None:
        effective["secret_ref"] = clean_sec
    return effective


def expand_catalog_fallback_chain(
    seed_model_ids: Sequence[str],
    models_by_id: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Expand candidate ``model_id`` seeds along acyclic catalog ``fallback_chain`` edges."""
    ordered: list[str] = []
    visited: set[str] = set()
    queue = [str(item).strip() for item in seed_model_ids if isinstance(item, str) and item.strip()]
    while queue:
        current = queue.pop(0)
        if current in visited:
            continue
        visited.add(current)
        if current not in models_by_id:
            continue
        ordered.append(current)
        fallbacks = models_by_id[current].get("fallback_chain", [])
        if isinstance(fallbacks, list):
            for target in fallbacks:
                cleaned = _optional_clean_str(target)
                if cleaned is not None and cleaned not in visited:
                    queue.append(cleaned)
    return ordered


def _resolve_adapter_for_slot(
    adapters: ModelAdapter | Mapping[str, ModelAdapter],
    adapter_type: str,
) -> ModelAdapter | None:
    """Resolve one ``ModelAdapter`` instance for ``adapter_type`` from single or mapped input."""
    if isinstance(adapters, Mapping):
        return adapters.get(adapter_type)
    return adapters
