"""Read-only present-tense local tag, cloud cache, and outage watchlist gates for onboarding."""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.eval_parts.execution.modality import classify_model_modality
from adapters.onboarding_parts.discovery import discover_local_runtime_models
from adapters.onboarding_parts.model_watchlist import (
    load_model_watchlist,
    resolve_model_watchlist_path,
)
from adapters.onboarding_parts.provider_cache import (
    load_provider_models_cache,
    norm_model_key,
    resolve_provider_cache_path,
)
from adapters.onboarding_parts.slots import match_local_model_tag
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

from .model_onboard_exclusions import (
    CatalogExclusionIndex,
    build_catalog_exclusion_index,
    canonical_onboard_provider,
    expand_env_default_expr,
)

_ACTIVE_WATCHLIST_STATES: frozenset[str] = frozenset({"active", "candidate"})


@dataclass(frozen=True)
class AvailabilityContext:
    """Read-only catalog exclusion, watchlist, and present-tense availability snapshot."""

    cat_dir: Path
    exclusions: CatalogExclusionIndex
    local_tags: list[str] | None
    provider_discovered: Mapping[str, set[str]]
    watchlist_keys: set[tuple[str, str]]


def _clean_tag_list(raw: Any) -> list[str]:
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [str(tag).strip() for tag in raw if str(tag).strip()]


def _probe_local_runtime_tags(workspace_root: Path) -> tuple[list[str] | None, bool]:
    models_doc, m_err = load_catalog_payload(workspace_root / "catalogs" / "models.json")
    if m_err is not None or not isinstance(models_doc, Mapping):
        return None, False
    prof_doc, p_err = load_catalog_payload(workspace_root / "catalogs" / "onboarding_profiles.json")
    profiles = prof_doc if p_err is None and isinstance(prof_doc, Mapping) else None
    try:
        disc = discover_local_runtime_models(models_doc, onboarding_profiles=profiles)
    except Exception:
        return None, False
    if not disc.get("any_reachable"):
        return None, False
    return _clean_tag_list(disc.get("discovered_models")), True


def resolve_live_local_tags(
    workspace_root: Path, *, local_tags: Sequence[str] | None = None
) -> tuple[list[str] | None, bool]:
    """Return ``(tags, checked)`` from injected tags or read-only local Ollama discovery."""
    if local_tags is not None:
        return _clean_tag_list(local_tags), True
    if "unittest" in sys.modules:
        return None, False
    return _probe_local_runtime_tags(workspace_root)


def _add_discovered_models(bucket: set[str], raw_models: Any) -> None:
    if not isinstance(raw_models, Sequence) or isinstance(raw_models, str | bytes):
        return
    for item in raw_models:
        if text := str(item or "").strip():
            bucket.add(text.lower())
            if norm := norm_model_key(text):
                bucket.add(norm)


def load_provider_discovered_keys(
    workspace_root: Path,
    *,
    provider_models_cache: Mapping[str, Any] | None = None,
    provider_models_cache_path: Path | str | None = None,
) -> dict[str, set[str]]:
    """Load non-empty cached live model sets keyed by canonical cloud provider."""
    doc: Mapping[str, Any] = (
        provider_models_cache
        if isinstance(provider_models_cache, Mapping)
        else load_provider_models_cache(
            resolve_provider_cache_path(provider_models_cache_path, workspace_root=workspace_root)
        )
    )
    out: dict[str, set[str]] = {}
    raw_providers = doc.get("providers")
    if isinstance(raw_providers, Mapping):
        for raw_key, entry in raw_providers.items():
            if not isinstance(entry, Mapping) or not entry.get("reachable", True):
                continue
            prov_raw = str(entry.get("provider") or "").strip() or str(raw_key).split("|", 1)[0]
            if prov := canonical_onboard_provider(prov_raw):
                _add_discovered_models(out.setdefault(prov, set()), entry.get("discovered_models"))
    else:
        for raw_prov, raw_models in doc.items():
            if prov := canonical_onboard_provider(raw_prov):
                _add_discovered_models(out.setdefault(prov, set()), raw_models)
    return {prov: models for prov, models in out.items() if models}


def load_watchlist_excluded_keys(
    workspace_root: Path,
    *,
    watchlist_state: Mapping[str, Any] | None = None,
    watchlist_path: Path | str | None = None,
) -> set[tuple[str, str]]:
    """Read ``(canonical_provider, normalized_model)`` pairs paused or on outage cooldown."""
    state: Mapping[str, Any] = (
        watchlist_state
        if isinstance(watchlist_state, Mapping)
        else load_model_watchlist(
            resolve_model_watchlist_path(watchlist_path, workspace_root=workspace_root)
        )
    )
    out: set[tuple[str, str]] = set()
    raw_entries = state.get("entries")
    if isinstance(raw_entries, Mapping):
        for raw_key, entry in raw_entries.items():
            if not isinstance(entry, Mapping):
                continue
            lifecycle = str(
                entry.get("lifecycle_state") or entry.get("status") or "temporarily_unavailable"
            ).strip()
            if lifecycle.lower() in _ACTIVE_WATCHLIST_STATES:
                continue
            parts = str(raw_key).split("|", 1)
            prov_raw = str(entry.get("provider") or (parts[0] if parts else "")).strip()
            up_raw = str(
                entry.get("upstream_model") or (parts[1] if len(parts) > 1 else "")
            ).strip()
            prov = canonical_onboard_provider(prov_raw)
            if prov and up_raw:
                out.add((prov, up_raw.lower()))
                if norm := norm_model_key(up_raw):
                    out.add((prov, norm))
    return out


def is_candidate_watchlisted(
    provider: str, upstream_model: str, *, watchlist_keys: set[tuple[str, str]]
) -> bool:
    """Return True when ``(provider, upstream_model)`` is paused or under outage cooldown."""
    if not watchlist_keys:
        return False
    prov = canonical_onboard_provider(provider)
    return (prov, upstream_model.strip().lower()) in watchlist_keys or (
        prov,
        norm_model_key(upstream_model),
    ) in watchlist_keys


def is_candidate_currently_available(
    provider: str,
    upstream_model: str,
    *,
    local_tags: Sequence[str] | None,
    provider_discovered: Mapping[str, set[str]],
) -> bool:
    """Verify present-tense local Ollama tag or cached cloud provider listing availability."""
    prov = canonical_onboard_provider(provider)
    if prov == "local_gpu":
        if local_tags is None:
            return True
        return match_local_model_tag(upstream_model, local_tags) is not None or norm_model_key(
            upstream_model
        ) in {norm_model_key(tag) for tag in local_tags}
    known = provider_discovered.get(prov)
    if not known:
        return True
    return upstream_model.strip().lower() in known or norm_model_key(upstream_model) in known


def build_availability_context(  # noqa: PLR0913
    workspace_root: Path,
    *,
    need_local: bool,
    exclusions: CatalogExclusionIndex | None = None,
    local_tags: Sequence[str] | None = None,
    provider_models_cache: Mapping[str, Any] | None = None,
    provider_models_cache_path: Path | str | None = None,
    watchlist_state: Mapping[str, Any] | None = None,
    watchlist_path: Path | str | None = None,
) -> AvailabilityContext:
    """Assemble read-only catalog exclusions, watchlist, and live availability state."""
    return AvailabilityContext(
        cat_dir=workspace_root / "catalogs",
        exclusions=exclusions or build_catalog_exclusion_index(workspace_root),
        local_tags=(
            resolve_live_local_tags(workspace_root, local_tags=local_tags)[0]
            if need_local
            else None
        ),
        provider_discovered=load_provider_discovered_keys(
            workspace_root,
            provider_models_cache=provider_models_cache,
            provider_models_cache_path=provider_models_cache_path,
        ),
        watchlist_keys=load_watchlist_excluded_keys(
            workspace_root, watchlist_state=watchlist_state, watchlist_path=watchlist_path
        ),
    )


def skip_reason_for_candidate(item: Mapping[str, Any], ctx: AvailabilityContext) -> str | None:
    """Classify non-eligible candidates ahead of graduation floor checks."""
    prov, up, lin = item["provider"], item["upstream_model"], item["canonical_lineage"]
    if classify_model_modality(up, prov, catalogs_dir=ctx.cat_dir) != "chat":
        return "non_chat"
    if ctx.exclusions.is_excluded(prov, up, lin):
        return "already_cataloged_or_retired"
    if is_candidate_watchlisted(prov, up, watchlist_keys=ctx.watchlist_keys):
        return "watchlist_or_paused"
    if not is_candidate_currently_available(
        prov, up, local_tags=ctx.local_tags, provider_discovered=ctx.provider_discovered
    ):
        return "not_currently_available"
    return None


__all__ = [
    "AvailabilityContext",
    "CatalogExclusionIndex",
    "build_availability_context",
    "build_catalog_exclusion_index",
    "canonical_onboard_provider",
    "expand_env_default_expr",
    "is_candidate_currently_available",
    "is_candidate_watchlisted",
    "load_provider_discovered_keys",
    "load_watchlist_excluded_keys",
    "resolve_live_local_tags",
    "skip_reason_for_candidate",
]
