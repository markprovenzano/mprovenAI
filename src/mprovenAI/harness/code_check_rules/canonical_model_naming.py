"""Pure-stdlib canonical model-slot naming, legacy alias mapping, and blocking gate."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks.live_wiring import (
    validate_cross_catalog_model_references,
)
from mprovenAI.harness.catalog_hygiene_checks.shard_loader import load_catalog_payload

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_VALID_SLOT_KINDS: frozenset[str] = frozenset({"concrete", "template", "meta_router"})
_DISALLOWED_GENERIC_SUFFIXES: tuple[str, ...] = (
    "_default",
    "_fast",
    "_free",
    "_compat",
    "_reasoning",
)
_DISALLOWED_PREFIXES: tuple[str, ...] = ("mod-",)
_LOCAL_PROVIDERS: frozenset[str] = frozenset(
    {
        "local",
        "local_gpu",
        "local_cpu",
        "ollama",
        "vllm",
        "llama_cpp",
        "lm_studio",
        "local_openai_compatible",
    }
)
_LOCAL_ADAPTER_TYPES: frozenset[str] = frozenset({"ollama", "vllm", "local_subprocess"})
_CLOUD_PROVIDER_TOKENS: Mapping[str, str] = {
    "google_gemini": "google",
    "google": "google",
    "gemini": "google",
    "groq": "groq",
    "nvidia_nim": "nvidia_nim",
    "nvidia": "nvidia_nim",
    "cohere": "cohere",
    "openrouter": "openrouter",
    "cloudflare_workers_ai": "cloudflare",
    "cloudflare": "cloudflare",
    "zai": "zai",
    "mistral": "mistral",
    "sambanova": "sambanova",
}
_META_ROUTER_UPSTREAMS: frozenset[str] = frozenset({"openrouter/free", "openrouter/auto"})
_MIN_ORG_STEM_LEN = 4


def _slugify(raw: str) -> str:
    return _SLUG_RE.sub("_", raw.strip().lower()).strip("_")


def _resolve_scope(
    provider: str,
    *,
    scope: str | None = None,
    adapter_type: str | None = None,
) -> str:
    if isinstance(scope, str) and scope.strip().lower() in {"cloud", "local"}:
        return scope.strip().lower()
    prov_l = provider.strip().lower()
    adapt_l = str(adapter_type or "").strip().lower()
    if prov_l in _LOCAL_PROVIDERS or adapt_l in _LOCAL_ADAPTER_TYPES:
        return "local"
    return "cloud"


def _canonical_provider_token(
    provider: str, *, resolved_scope: str, adapter_type: str | None = None
) -> str:
    prov_l, adapt_l = _slugify(provider), _slugify(adapter_type or "")
    if resolved_scope == "local":
        if adapt_l == "vllm" or prov_l == "vllm":
            return "vllm"
        if adapt_l == "ollama" or prov_l in {"ollama", "local_gpu", "local_cpu", "local"}:
            return "ollama"
        if adapt_l == "openai_compatible" or prov_l in {
            "local_openai_compatible",
            "lm_studio",
            "llama_cpp",
        }:
            return "openai_compatible"
        return prov_l.removeprefix("local_") or "ollama"
    return _CLOUD_PROVIDER_TOKENS.get(prov_l, prov_l or "provider")


def _strip_upstream_wrappers(upstream_model: str) -> str:
    raw = upstream_model.strip()
    lower = raw.lower()
    if lower.startswith("models/"):
        raw = raw[len("models/") :].strip()
    elif lower.startswith("@cf/"):
        raw = raw[len("@cf/") :].strip()
    if raw.lower().endswith(":latest"):
        raw = raw[: -len(":latest")].strip()
    return raw


def _should_drop_slash_org(
    org_slug: str, rest_slug: str, prov_token: str, resolved_scope: str = ""
) -> bool:
    if not org_slug or not rest_slug:
        return False
    prov_head = prov_token.split("_", 1)[0]
    if org_slug in {prov_token, prov_head, resolved_scope}:
        return True
    org_bare = org_slug.removesuffix("_ai").removesuffix("ai")
    return len(org_bare) >= _MIN_ORG_STEM_LEN and (
        rest_slug == org_bare or rest_slug.startswith(f"{org_bare}_")
    )


def _endpoint_model_slug(upstream_model: str, prov_token: str, resolved_scope: str = "") -> str:
    raw = _strip_upstream_wrappers(upstream_model)
    if "/" in raw:
        org, rest = raw.split("/", 1)
        org_slug, rest_slug = _slugify(org), _slugify(rest)
        if _should_drop_slash_org(org_slug, rest_slug, prov_token, resolved_scope):
            return rest_slug
        return _slugify(raw)
    return _slugify(raw)


def derive_canonical_model_slot_id(
    provider: str,
    upstream_model: str,
    *,
    scope: str | None = None,
    adapter_type: str | None = None,
) -> str:
    """Derive ``<scope>_<provider>_<endpoint_model_slug>`` deterministically."""
    resolved_scope = _resolve_scope(provider, scope=scope, adapter_type=adapter_type)
    prov_token = _canonical_provider_token(
        provider, resolved_scope=resolved_scope, adapter_type=adapter_type
    )
    slug = _endpoint_model_slug(upstream_model, prov_token, resolved_scope)
    if not slug:
        return f"{resolved_scope}_{prov_token}_slot"
    return f"{resolved_scope}_{prov_token}_{slug}"


def _extract_models_list(
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> list[Mapping[str, Any]]:
    raw = (
        models_catalog.get("models", []) if isinstance(models_catalog, Mapping) else models_catalog
    )
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [entry for entry in raw if isinstance(entry, Mapping)]


def build_legacy_slot_alias_map(
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> dict[str, str]:
    """Return ``{legacy_slot_id: canonical_model_id}`` for every declared legacy alias."""
    aliases: dict[str, str] = {}
    for entry in _extract_models_list(models_catalog):
        canonical_id = str(entry.get("model_id") or "").strip()
        raw_legacy = entry.get("legacy_slot_ids")
        if (
            not canonical_id
            or not isinstance(raw_legacy, Sequence)
            or isinstance(raw_legacy, str | bytes)
        ):
            continue
        for item in raw_legacy:
            legacy_id = str(item or "").strip()
            if legacy_id and legacy_id != canonical_id:
                aliases[legacy_id] = canonical_id
    return aliases


def _is_meta_router_upstream(upstream_model: str) -> bool:
    norm = upstream_model.strip().lower()
    return norm in _META_ROUTER_UPSTREAMS or norm.endswith(("/free", "/auto"))


def _entry_scope(entry: Mapping[str, Any]) -> str:
    privacy = str(entry.get("privacy_tier") or "").strip().lower()
    tier = str(entry.get("tier") or "").strip().lower()
    if privacy == "local_only" or tier == "local":
        return "local"
    return _resolve_scope(
        str(entry.get("provider") or ""),
        adapter_type=str(entry.get("adapter_type") or "") or None,
    )


def _check_concrete_slot(entry: Mapping[str, Any], model_id: str, upstream: str) -> list[str]:
    errors: list[str] = []
    if _is_meta_router_upstream(upstream):
        errors.append(
            f"{model_id}: meta-router upstream_model {upstream!r} must declare "
            "slot_kind='meta_router'"
        )
        return errors
    for prefix in _DISALLOWED_PREFIXES:
        if model_id.startswith(prefix):
            errors.append(f"{model_id}: concrete slot must omit legacy prefix {prefix!r}")
    scope = _entry_scope(entry)
    provider = str(entry.get("provider") or "")
    adapter_type = str(entry.get("adapter_type") or "") or None
    prov_token = _canonical_provider_token(
        provider, resolved_scope=scope, adapter_type=adapter_type
    )
    slug = _endpoint_model_slug(upstream, prov_token)
    for suffix in _DISALLOWED_GENERIC_SUFFIXES:
        if model_id.endswith(suffix) and not slug.endswith(suffix):
            errors.append(f"{model_id}: concrete slot must omit generic suffix {suffix!r}")
    expected = derive_canonical_model_slot_id(
        provider, upstream, scope=scope, adapter_type=adapter_type
    )
    if model_id != expected:
        errors.append(
            f"{model_id}: expected canonical model_id {expected!r} "
            f"for provider={provider!r} upstream_model={upstream!r}"
        )
    return errors


def _check_meta_router_slot(entry: Mapping[str, Any], model_id: str, upstream: str) -> list[str]:
    errors: list[str] = []
    for prefix in _DISALLOWED_PREFIXES:
        if model_id.startswith(prefix):
            errors.append(f"{model_id}: meta_router slot must omit legacy prefix {prefix!r}")
    scope = _entry_scope(entry)
    prov_token = _canonical_provider_token(
        str(entry.get("provider") or ""),
        resolved_scope=scope,
        adapter_type=str(entry.get("adapter_type") or "") or None,
    )
    expected_prefix = f"{scope}_{prov_token}_"
    if not model_id.startswith(expected_prefix):
        errors.append(
            f"{model_id}: meta_router slot must begin with {expected_prefix!r} "
            f"for upstream_model={upstream!r}"
        )
    for suffix in _DISALLOWED_GENERIC_SUFFIXES:
        if model_id.endswith(suffix):
            errors.append(f"{model_id}: meta_router slot must omit generic suffix {suffix!r}")
    return errors


def _validate_entry_legacy_ids(
    model_id: str,
    raw_legacy: Any,
    *,
    active_ids: set[str],
    seen_legacy: dict[str, str],
) -> list[str]:
    if raw_legacy is None:
        return []
    if not isinstance(raw_legacy, list):
        return [f"{model_id}: legacy_slot_ids must be a list of non-empty strings"]
    errors: list[str] = []
    local_seen: set[str] = set()
    for raw_item in raw_legacy:
        if not isinstance(raw_item, str) or not raw_item.strip():
            errors.append(f"{model_id}: legacy_slot_ids entries must be non-empty strings")
            continue
        alias = raw_item.strip()
        if alias in local_seen:
            errors.append(f"{model_id}: duplicate legacy_slot_id {alias!r}")
        local_seen.add(alias)
        if alias in active_ids:
            errors.append(f"{model_id}: legacy_slot_id {alias!r} collides with cataloged model_id")
        elif alias in seen_legacy:
            errors.append(
                f"{model_id}: legacy_slot_id {alias!r} collides with slot {seen_legacy[alias]!r}"
            )
        else:
            seen_legacy[alias] = model_id
    return errors


def _check_legacy_aliases(models: Sequence[Mapping[str, Any]]) -> list[str]:
    errors: list[str] = []
    active_ids = {m for e in models if (m := str(e.get("model_id") or "").strip())}
    seen_legacy: dict[str, str] = {}
    for entry in models:
        mid = str(entry.get("model_id") or "").strip()
        raw = entry.get("legacy_slot_ids")
        errors.extend(
            _validate_entry_legacy_ids(mid, raw, active_ids=active_ids, seen_legacy=seen_legacy)
        )
    return errors


def _validate_single_slot(entry: Mapping[str, Any]) -> list[str]:
    model_id = str(entry.get("model_id") or "").strip()
    if not model_id:
        return ["models catalog entry missing non-empty model_id"]
    slot_kind = str(entry.get("slot_kind") or "").strip()
    if slot_kind not in _VALID_SLOT_KINDS:
        return [
            f"{model_id}: slot_kind must be one of {sorted(_VALID_SLOT_KINDS)} "
            f"(got {entry.get('slot_kind')!r})"
        ]
    raw_up = entry.get("upstream_model")
    upstream = raw_up.strip() if isinstance(raw_up, str) else ""
    if not upstream:
        return (
            []
            if slot_kind == "template"
            else [f"{model_id}: slot with null upstream_model must declare slot_kind='template'"]
        )
    if slot_kind == "template":
        return [f"{model_id}: template slot must keep upstream_model=null (got {upstream!r})"]
    return (
        _check_meta_router_slot(entry, model_id, upstream)
        if slot_kind == "meta_router"
        else _check_concrete_slot(entry, model_id, upstream)
    )


def canonical_model_slot_naming_check(base_dir: Path = Path(".")) -> list[str]:
    """Validate canonical slot naming, ``slot_kind`` parity, and collision-free legacy aliases."""
    models_path = base_dir / "catalogs" / "models.json"
    payload, err = load_catalog_payload(models_path)
    if err is not None or not isinstance(payload, Mapping):
        return [err or f"unable to load {models_path}"]
    raw_models = payload.get("models")
    if not isinstance(raw_models, list):
        return [f"{models_path}: missing or invalid 'models' array"]
    models = [entry for entry in raw_models if isinstance(entry, Mapping)]
    errors: list[str] = []
    for entry in models:
        errors.extend(_validate_single_slot(entry))
    errors.extend(_check_legacy_aliases(models))
    errors.extend(validate_cross_catalog_model_references(base_dir, models=models))
    return errors


__all__ = [
    "build_legacy_slot_alias_map",
    "canonical_model_slot_naming_check",
    "derive_canonical_model_slot_id",
]
