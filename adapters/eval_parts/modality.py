"""Declarative vendor-agnostic non-chat modality loading and model classification."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import load_catalog_payload

from .modality_lifecycle import (
    LIFECYCLE_ACTIVE,
    LIFECYCLE_CANDIDATE,
    LIFECYCLE_DEFERRED_MODALITY,
    LIFECYCLE_RETIRED,
    LIFECYCLE_TEMPORARILY_UNAVAILABLE,
    is_modality_deferred,
    load_modality_eval_harnesses,
    resolve_modality_harness,
)
from .modality_metadata import classify_modality_from_metadata

_SHORT_TOKEN_MAX_LEN = 3
_SPECIALIZED_NON_CHAT_MODALITIES: frozenset[str] = frozenset(
    {
        "audio_tts",
        "audio_stt",
        "embeddings",
        "rerank",
        "image_video",
        "moderation",
        "completions_fim",
        "ner_extraction",
        "batch_endpoint",
    }
)

_FALLBACK_NON_CHAT_PATTERNS: tuple[str, ...] = (
    "embed",
    "embedding",
    "rerank",
    "whisper",
    "tts",
    "stt",
    "transcribe",
    "speech",
    "audio",
    "voice",
    "music",
    "diffusion",
    "video",
    "moderation",
    "guard",
    "shield",
    "safeguard",
    "ocr",
    "retriever",
)

_FALLBACK_NON_CHAT_MODALITY_PATTERNS: dict[str, str] = {
    "fim": "completions_fim",
    "infill": "completions_fim",
    "ner": "ner_extraction",
    ":batch": "batch_endpoint",
    "tts": "audio_tts",
    "speech": "audio_tts",
    "voice": "audio_tts",
    "audio": "audio_tts",
    "music": "audio_tts",
    "sound": "audio_tts",
    "realtime": "audio_tts",
    "stt": "audio_stt",
    "transcribe": "audio_stt",
    "transcription": "audio_stt",
    "embed": "embeddings",
    "embedding": "embeddings",
    "retriever": "embeddings",
    "rerank": "rerank",
    "moderation": "moderation",
    "guard": "moderation",
    "shield": "moderation",
    "safeguard": "moderation",
    "diffusion": "image_video",
    "image-gen": "image_video",
    "text-to-image": "image_video",
    "video": "image_video",
    "ocr": "image_video",
}


def _candidate_profile_paths(catalogs_dir: Path | None) -> list[Path]:
    paths: list[Path] = []
    if catalogs_dir is not None:
        paths.append(catalogs_dir / "onboarding_profiles.json")
    paths.append(Path("catalogs/onboarding_profiles.json"))
    return paths


def load_non_chat_modality_patterns(catalogs_dir: Path | None = None) -> dict[str, str]:
    """Load declarative ``non_chat_modality_patterns`` from ``onboarding_profiles.json``."""
    for path in _candidate_profile_paths(catalogs_dir):
        if not path.is_file():
            continue
        payload, err = load_catalog_payload(path)
        if err is None and isinstance(payload, Mapping):
            raw_map = payload.get("non_chat_modality_patterns")
            if isinstance(raw_map, Mapping) and raw_map:
                cleaned = {
                    str(tok).strip().lower(): str(mod).strip().lower()
                    for tok, mod in raw_map.items()
                    if str(tok).strip() and str(mod).strip()
                }
                if cleaned:
                    return cleaned
    return dict(_FALLBACK_NON_CHAT_MODALITY_PATTERNS)


def load_non_chat_model_patterns(catalogs_dir: Path | None = None) -> tuple[str, ...]:
    """Load declarative ``non_chat_model_patterns`` from ``catalogs/onboarding_profiles.json``."""
    for path in _candidate_profile_paths(catalogs_dir):
        if not path.is_file():
            continue
        payload, err = load_catalog_payload(path)
        if err is None and isinstance(payload, Mapping):
            raw = payload.get("non_chat_model_patterns")
            if isinstance(raw, list) and raw:
                cleaned = tuple(str(item).strip().lower() for item in raw if str(item).strip())
                if cleaned:
                    return cleaned
    return _FALLBACK_NON_CHAT_PATTERNS


def normalize_modality_patterns(
    modality_patterns: Mapping[str, str] | None, catalogs_dir: Path | None = None
) -> dict[str, str]:
    """Normalize an explicit token->modality map or load from ``onboarding_profiles.json``."""
    if modality_patterns is None:
        return load_non_chat_modality_patterns(catalogs_dir)
    return {
        str(tok).strip().lower(): str(mod).strip().lower()
        for tok, mod in modality_patterns.items()
        if str(tok).strip() and str(mod).strip()
    }


def normalize_legacy_non_chat_patterns(
    patterns: Any, catalogs_dir: Path | None = None
) -> tuple[str, ...]:
    """Normalize an explicit legacy token sequence or load from ``onboarding_profiles.json``."""
    if patterns is None:
        return load_non_chat_model_patterns(catalogs_dir)
    return tuple(str(p).strip().lower() for p in patterns if str(p).strip())


def _matches_non_chat_pattern(lowered: str, token: str) -> bool:
    if len(token) <= _SHORT_TOKEN_MAX_LEN:
        return re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", lowered) is not None
    return token in lowered


def _match_modality_token(lowered: str, active_map: Mapping[str, str]) -> str | None:
    for token, modality in sorted(active_map.items(), key=lambda p: (-len(p[0]), p[0])):
        if _matches_non_chat_pattern(lowered, token):
            return modality
    return None


def classify_model_modality(  # noqa: PLR0913
    model_id: str,
    provider: str = "",
    *,
    model_metadata: Mapping[str, Any] | None = None,
    modality_patterns: Mapping[str, str] | None = None,
    patterns: Sequence[str] | None = None,
    catalogs_dir: Path | None = None,
) -> str:
    """Return ``'chat'`` or the explicit non-chat modality tag for ``model_id``."""
    clean = model_id.strip()
    if not clean:
        return "invalid"
    _ = provider
    from_meta = classify_modality_from_metadata(model_metadata)
    if from_meta in _SPECIALIZED_NON_CHAT_MODALITIES:
        return from_meta
    lowered = clean.lower()
    if patterns is not None and modality_patterns is None:
        legacy = normalize_legacy_non_chat_patterns(patterns, catalogs_dir)
        return "non_chat" if any(_matches_non_chat_pattern(lowered, t) for t in legacy) else "chat"
    active_map = normalize_modality_patterns(modality_patterns, catalogs_dir)
    if matched := _match_modality_token(lowered, active_map):
        return matched
    legacy = normalize_legacy_non_chat_patterns(patterns, catalogs_dir)
    return "non_chat" if any(_matches_non_chat_pattern(lowered, t) for t in legacy) else "chat"


def is_chat_capable_model(  # noqa: PLR0913
    model_id: str,
    provider: str = "",
    *,
    model_metadata: Mapping[str, Any] | None = None,
    modality_patterns: Mapping[str, str] | None = None,
    patterns: Sequence[str] | None = None,
    catalogs_dir: Path | None = None,
) -> bool:
    """Return True when ``model_id`` classifies as chat rather than a specialized modality."""
    return (
        classify_model_modality(
            model_id,
            provider,
            model_metadata=model_metadata,
            modality_patterns=modality_patterns,
            patterns=patterns,
            catalogs_dir=catalogs_dir,
        )
        == "chat"
    )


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
