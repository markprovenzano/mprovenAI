"""Declarative 4-state model lifecycle and capability-gated modality holding pen."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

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

FALLBACK_NON_CHAT_PATTERNS: tuple[str, ...] = (
    "embed",
    "embedding",
    "rerank",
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

FALLBACK_NON_CHAT_MODALITY_PATTERNS: dict[str, str] = {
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
    "lyria": "audio_tts",
    "stt": "audio_stt",
    "transcribe": "audio_stt",
    "transcription": "audio_stt",
    "smart-turn": "audio_stt",
    "turn-detect": "audio_stt",
    "-live": "audio_stt",
    "live-": "audio_stt",
    "embed": "embeddings",
    "embedding": "embeddings",
    "nvclip": "embeddings",
    "retriever": "embeddings",
    "rerank": "rerank",
    "distilbert": "classification",
    "-sst-": "classification",
    "moderation": "moderation",
    "guard": "moderation",
    "shield": "moderation",
    "safeguard": "moderation",
    "diffusion": "image_video",
    "image-gen": "image_video",
    "text-to-image": "image_video",
    "-image-": "image_video",
    "-image": "image_video",
    "video": "image_video",
    "ocr": "image_video",
    "genie": "image_video",
    "robotics": "specialized_agent",
    "computer-use": "specialized_agent",
    "deep-research": "specialized_agent",
    "aqa": "specialized_agent",
    "parse-": "document_parsing",
    "-parse": "document_parsing",
    "docparse": "document_parsing",
    "-translate": "translation",
    "translate-": "translation",
    "translation": "translation",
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


__all__ = [
    "FALLBACK_NON_CHAT_MODALITY_PATTERNS",
    "FALLBACK_NON_CHAT_PATTERNS",
    "LIFECYCLE_ACTIVE",
    "LIFECYCLE_CANDIDATE",
    "LIFECYCLE_DEFERRED_MODALITY",
    "LIFECYCLE_RETIRED",
    "LIFECYCLE_TEMPORARILY_UNAVAILABLE",
    "is_modality_deferred",
    "load_modality_eval_harnesses",
    "resolve_modality_harness",
]
