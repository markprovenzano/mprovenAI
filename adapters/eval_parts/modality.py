"""Declarative vendor-agnostic non-chat modality loading and model classification."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.contract_parts.modality_metadata import (
    classify_model_modality,
    is_chat_capable_model,
    load_non_chat_modality_patterns,
    load_non_chat_model_patterns,
    normalize_legacy_non_chat_patterns,
    normalize_modality_patterns,
)

from .modality_lifecycle import (
    FALLBACK_NON_CHAT_MODALITY_PATTERNS,
    FALLBACK_NON_CHAT_PATTERNS,
    LIFECYCLE_ACTIVE,
    LIFECYCLE_CANDIDATE,
    LIFECYCLE_DEFERRED_MODALITY,
    LIFECYCLE_RETIRED,
    LIFECYCLE_TEMPORARILY_UNAVAILABLE,
    is_modality_deferred,
    load_modality_eval_harnesses,
    resolve_modality_harness,
)

_FALLBACK_NON_CHAT_PATTERNS = FALLBACK_NON_CHAT_PATTERNS
_FALLBACK_NON_CHAT_MODALITY_PATTERNS = FALLBACK_NON_CHAT_MODALITY_PATTERNS


def classify_model_lifecycle_state(  # noqa: PLR0913
    model_id: str,
    provider: str = "",
    *,
    model_metadata: Mapping[str, Any] | None = None,
    is_retired: bool = False,
    is_temporarily_unavailable: bool = False,
    is_active_slot: bool = False,
    modality_patterns: Mapping[str, str] | None = None,
    modality_harnesses: Mapping[str, Mapping[str, Any]] | None = None,
    active_harnesses: Sequence[str] | set[str] | frozenset[str] | None = None,
    catalogs_dir: Path | None = None,
) -> dict[str, Any]:
    """Classify a model across active/candidate, outage watchlist, deferred modality, or retired."""
    modality = classify_model_modality(
        model_id,
        provider,
        model_metadata=model_metadata,
        modality_patterns=modality_patterns,
        catalogs_dir=catalogs_dir,
    )
    req_harness, harness_active = resolve_modality_harness(
        modality,
        modality_harnesses=modality_harnesses,
        active_harnesses=active_harnesses,
        catalogs_dir=catalogs_dir,
    )
    if is_retired:
        state = LIFECYCLE_RETIRED
    elif modality != "chat" and not harness_active:
        state = LIFECYCLE_DEFERRED_MODALITY
    elif is_temporarily_unavailable:
        state = LIFECYCLE_TEMPORARILY_UNAVAILABLE
    else:
        state = LIFECYCLE_ACTIVE if is_active_slot else LIFECYCLE_CANDIDATE
    return {
        "lifecycle_state": state,
        "modality": modality,
        "required_harness": req_harness,
        "harness_active": harness_active,
    }


def _lookup_model_meta(
    provider_model_metadata: Mapping[str, Mapping[str, Mapping[str, Any]]] | None,
    prov: str,
    mid: str,
) -> Mapping[str, Any] | None:
    if not isinstance(provider_model_metadata, Mapping):
        return None
    prov_meta = provider_model_metadata.get(prov)
    if not isinstance(prov_meta, Mapping):
        return None
    return prov_meta.get(mid.strip().lower()) or prov_meta.get(mid)


def collect_deferred_modality_models(  # noqa: PLR0913
    provider_models: Mapping[str, Sequence[str]],
    *,
    provider_model_metadata: Mapping[str, Mapping[str, Mapping[str, Any]]] | None = None,
    modality_patterns: Mapping[str, str] | None = None,
    modality_harnesses: Mapping[str, Mapping[str, Any]] | None = None,
    active_harnesses: Sequence[str] | set[str] | frozenset[str] | None = None,
    catalogs_dir: Path | None = None,
) -> dict[str, Any]:
    """Park non-chat models lacking an active eval harness into the read-only holding pen."""
    active_map = normalize_modality_patterns(modality_patterns, catalogs_dir)
    harnesses = (
        modality_harnesses
        if modality_harnesses is not None
        else load_modality_eval_harnesses(catalogs_dir)
    )
    entries: list[dict[str, str]] = []
    by_modality: dict[str, int] = {}
    for prov in sorted(provider_models):
        for raw_mid in provider_models[prov]:
            mid = str(raw_mid).strip()
            if not mid:
                continue
            mod = classify_model_modality(
                mid,
                prov,
                model_metadata=_lookup_model_meta(provider_model_metadata, prov, mid),
                modality_patterns=active_map,
                catalogs_dir=catalogs_dir,
            )
            req, is_active = resolve_modality_harness(
                mod,
                modality_harnesses=harnesses,
                active_harnesses=active_harnesses,
                catalogs_dir=catalogs_dir,
            )
            if mod not in {"chat", "invalid"} and not is_active:
                by_modality[mod] = by_modality.get(mod, 0) + 1
                entries.append(
                    {
                        "provider": prov,
                        "upstream_model": mid,
                        "modality": mod,
                        "required_harness": req or f"{mod}_eval",
                        "lifecycle_state": LIFECYCLE_DEFERRED_MODALITY,
                    }
                )
    entries.sort(key=lambda r: (r["modality"], r["provider"], r["upstream_model"]))
    return {
        "count": len(entries),
        "by_modality": dict(sorted(by_modality.items())),
        "entries": entries,
        "catalogs_mutated": False,
    }


__all__ = [
    "LIFECYCLE_ACTIVE",
    "LIFECYCLE_CANDIDATE",
    "LIFECYCLE_DEFERRED_MODALITY",
    "LIFECYCLE_RETIRED",
    "LIFECYCLE_TEMPORARILY_UNAVAILABLE",
    "classify_model_lifecycle_state",
    "classify_model_modality",
    "collect_deferred_modality_models",
    "is_chat_capable_model",
    "is_modality_deferred",
    "load_modality_eval_harnesses",
    "load_non_chat_modality_patterns",
    "load_non_chat_model_patterns",
    "normalize_legacy_non_chat_patterns",
    "normalize_modality_patterns",
    "resolve_modality_harness",
]
