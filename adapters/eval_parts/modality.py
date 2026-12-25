"""Declarative vendor-agnostic non-chat modality loading and model classification."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import load_catalog_payload

_SHORT_TOKEN_MAX_LEN = 3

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


def classify_model_modality(
    model_id: str,
    provider: str = "",
    *,
    modality_patterns: Mapping[str, str] | None = None,
    patterns: Sequence[str] | None = None,
    catalogs_dir: Path | None = None,
) -> str:
    """Return ``'chat'`` or the explicit non-chat modality tag for ``model_id``."""
    clean = model_id.strip()
    if not clean:
        return "invalid"
    _ = provider
    lowered = clean.lower()
    if patterns is not None and modality_patterns is None:
        legacy = normalize_legacy_non_chat_patterns(patterns, catalogs_dir)
        return "non_chat" if any(_matches_non_chat_pattern(lowered, t) for t in legacy) else "chat"
    active_map = normalize_modality_patterns(modality_patterns, catalogs_dir)
    if matched := _match_modality_token(lowered, active_map):
        return matched
    legacy = normalize_legacy_non_chat_patterns(patterns, catalogs_dir)
    return "non_chat" if any(_matches_non_chat_pattern(lowered, t) for t in legacy) else "chat"


def is_chat_capable_model(
    model_id: str,
    provider: str = "",
    *,
    modality_patterns: Mapping[str, str] | None = None,
    patterns: Sequence[str] | None = None,
    catalogs_dir: Path | None = None,
) -> bool:
    """Return True when ``model_id`` classifies as chat rather than a specialized modality."""
    return (
        classify_model_modality(
            model_id,
            provider,
            modality_patterns=modality_patterns,
            patterns=patterns,
            catalogs_dir=catalogs_dir,
        )
        == "chat"
    )


__all__ = [
    "classify_model_modality",
    "is_chat_capable_model",
    "load_non_chat_modality_patterns",
    "load_non_chat_model_patterns",
    "normalize_legacy_non_chat_patterns",
    "normalize_modality_patterns",
]
