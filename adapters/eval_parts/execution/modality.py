"""Declarative 4-state model lifecycle, modality holding pen, and model modality classification."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.contract_parts.modality_metadata import (
    FALLBACK_NON_CHAT_MODALITY_PATTERNS,
    FALLBACK_NON_CHAT_PATTERNS,
    classify_model_modality,
    is_chat_capable_model,
    load_non_chat_modality_patterns,
    load_non_chat_model_patterns,
    normalize_legacy_non_chat_patterns,
    normalize_modality_patterns,
)
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

LIFECYCLE_ACTIVE = "active"

LIFECYCLE_CANDIDATE = "candidate"

LIFECYCLE_TEMPORARILY_UNAVAILABLE = "temporarily_unavailable"

LIFECYCLE_DEFERRED_MODALITY = "deferred_modality"

LIFECYCLE_RETIRED = "retired"

_FALLBACK_MODALITY_HARNESSES: dict[str, dict[str, str]] = {
    "completions_fim": {"required_harness": "fim_completion_eval", "status": "planned"},
    "ner_extraction": {"required_harness": "ner_extraction_eval", "status": "planned"},
    "embeddings": {"required_harness": "embeddings_retrieval_eval", "status": "planned"},
    "rerank": {"required_harness": "rerank_eval", "status": "planned"},
    "audio_stt": {"required_harness": "audio_stt_eval", "status": "planned"},
    "audio_tts": {"required_harness": "audio_tts_eval", "status": "planned"},
    "image_video": {"required_harness": "multimodal_media_eval", "status": "planned"},
    "moderation": {"required_harness": "moderation_safety_eval", "status": "planned"},
    "batch_endpoint": {"required_harness": "batch_async_eval", "status": "planned"},
    "document_parsing": {"required_harness": "document_parsing_eval", "status": "planned"},
    "translation": {"required_harness": "translation_eval", "status": "planned"},
    "classification": {"required_harness": "classification_eval", "status": "planned"},
    "specialized_agent": {"required_harness": "specialized_agent_eval", "status": "planned"},
}


def _candidate_paths(catalogs_dir: Path | None) -> list[Path]:
    paths: list[Path] = []
    if catalogs_dir is not None:
        paths.append(catalogs_dir / "onboarding_profiles.json")
    paths.append(Path("catalogs/onboarding_profiles.json"))
    return paths


def load_modality_eval_harnesses(
    catalogs_dir: Path | None = None,
) -> dict[str, dict[str, str]]:
    """Load declarative ``modality_eval_harnesses`` from ``onboarding_profiles.json``."""
    for path in _candidate_paths(catalogs_dir):
        payload, err = load_catalog_payload(path)
        raw_map = (
            payload.get("modality_eval_harnesses")
            if err is None and isinstance(payload, Mapping)
            else None
        )
        if isinstance(raw_map, Mapping) and raw_map:
            cleaned = {
                str(mod).strip().lower(): {
                    "required_harness": str(spec.get("required_harness") or "").strip(),
                    "status": str(spec.get("status") or "planned").strip().lower(),
                }
                for mod, spec in raw_map.items()
                if isinstance(spec, Mapping)
                and str(mod).strip()
                and str(spec.get("required_harness") or "").strip()
            }
            if cleaned:
                return cleaned
    return {k: dict(v) for k, v in _FALLBACK_MODALITY_HARNESSES.items()}


def resolve_modality_harness(
    modality: str,
    *,
    modality_harnesses: Mapping[str, Mapping[str, Any]] | None = None,
    active_harnesses: Sequence[str] | set[str] | frozenset[str] | None = None,
    catalogs_dir: Path | None = None,
) -> tuple[str | None, bool]:
    """Return ``(required_harness, is_active)`` for ``modality``; ``'chat'`` is always active."""
    clean = modality.strip().lower()
    if clean == "chat":
        return "chat_eval", True
    if clean == "invalid":
        return None, False
    harnesses = (
        modality_harnesses
        if modality_harnesses is not None
        else load_modality_eval_harnesses(catalogs_dir)
    )
    spec = harnesses.get(clean)
    if isinstance(spec, Mapping):
        req = str(spec.get("required_harness") or f"{clean}_eval").strip()
        is_active = str(spec.get("status") or "").strip().lower() == "active"
    else:
        req = f"{clean}_eval"
        is_active = False
    active_set = {str(h).strip() for h in (active_harnesses or ()) if str(h).strip()}
    if req in active_set:
        is_active = True
    return req, is_active


def is_modality_deferred(
    modality: str,
    *,
    modality_harnesses: Mapping[str, Mapping[str, Any]] | None = None,
    active_harnesses: Sequence[str] | set[str] | frozenset[str] | None = None,
    catalogs_dir: Path | None = None,
) -> bool:
    """Return True when ``modality`` awaits an inactive eval harness in the holding pen."""
    clean = modality.strip().lower()
    if clean in {"chat", "invalid"}:
        return False
    _req, is_active = resolve_modality_harness(
        clean,
        modality_harnesses=modality_harnesses,
        active_harnesses=active_harnesses,
        catalogs_dir=catalogs_dir,
    )
    return not is_active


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
    "FALLBACK_NON_CHAT_MODALITY_PATTERNS",
    "FALLBACK_NON_CHAT_PATTERNS",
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
