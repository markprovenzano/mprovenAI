"""Layer 0 pure provider ``/models`` modality metadata and error-pattern classification."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import load_catalog_payload

_SHORT_TOKEN_MAX_LEN = 3
_GENERIC_TYPES: frozenset[str] = frozenset({"", "model", "llm", "foundation_model"})
_CHAT_ENDPOINTS: tuple[str, ...] = ("/chat/completions", "chat/completions", "messages", "chat")
_CHAT_METHODS: tuple[str, ...] = ("generatecontent", "chat", "bidi")
_CHAT_CAPABILITIES: frozenset[str] = frozenset({"chat", "chat_completions", "text_generation"})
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
        "document_parsing",
        "translation",
        "classification",
        "specialized_agent",
    }
)
_ENDPOINT_MODALITIES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("/audio/speech", "audio/speech", "/tts"), "audio_tts"),
    (("/audio/transcriptions", "/audio/translations", "audio/transcriptions"), "audio_stt"),
    (("/embeddings", "embeddings"), "embeddings"),
    (("/rerank", "rerank"), "rerank"),
    (("/moderations", "moderations"), "moderation"),
    (("/images/", "/videos", "images/generations"), "image_video"),
    (("/batches", "batches"), "batch_endpoint"),
    (("/completions",), "completions_fim"),
)
_METHOD_MODALITIES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("embed",), "embeddings"),
    (("rerank",), "rerank"),
    (("audio", "speech", "tts"), "audio_tts"),
    (("transcrib", "stt"), "audio_stt"),
    (("image", "video", "predict"), "image_video"),
)
_OUTPUT_MODALITIES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("audio", "speech", "tts"), "audio_tts"),
    (("image", "video"), "image_video"),
    (("embeddings", "embedding"), "embeddings"),
)
_TASK_NAME_MODALITIES: dict[str, str] = {
    "text generation": "chat",
    "text embeddings": "embeddings",
    "automatic speech recognition": "audio_stt",
    "text-to-image": "image_video",
    "translation": "translation",
}
_TYPE_MODALITIES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("tts", "text-to-speech", "text_to_speech", "audio_tts", "speech"), "audio_tts"),
    (("stt", "speech-to-text", "audio_stt", "transcribe", "transcription", "asr"), "audio_stt"),
    (("embed", "embedding", "embeddings", "retriever"), "embeddings"),
    (("rerank", "reranker"), "rerank"),
    (("moderation", "guard", "safety", "safeguard"), "moderation"),
    (("image", "video", "diffusion", "text-to-image", "image_video", "ocr"), "image_video"),
    (("fim", "infill", "completions_fim", "completion", "completions"), "completions_fim"),
    (("ner", "ner_extraction", "extraction"), "ner_extraction"),
    (("batch", "batch_endpoint"), "batch_endpoint"),
    (("parse", "document_parsing", "docparse"), "document_parsing"),
    (("translate", "translation"), "translation"),
)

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
FALLBACK_ACCESS_GATE_PATTERNS: tuple[str, ...] = (
    "requires terms acceptance",
    "accept the terms",
    "terms of service",
    "terms of use",
    "organization admin",
    "org admin",
    "access denied for model",
    "not authorized to access this model",
    "model access required",
    "request access",
    "accept terms",
    "license agreement",
)
FALLBACK_NON_CHAT_ENDPOINT_PATTERNS: tuple[str, ...] = (
    "requires a non-empty 'tools' array",
    "is not compatible with this api",
    "does not support chat",
    "not a chat model",
    "audio/speech",
    "only supports embeddings",
    "only supports audio",
    "use the embeddings endpoint",
    "use the audio/transcriptions endpoint",
    "model does not support chat completions",
    "required properties at '/audio'",
    "required properties at '/' are 'audio'",
)


def _str_list(raw: Any) -> list[str]:
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [str(item).strip().lower() for item in raw if str(item).strip()]


def _compact_capabilities(raw: Any) -> dict[str, bool] | list[str] | None:
    if isinstance(raw, Mapping):
        flags = {
            str(k).strip().lower(): bool(v)
            for k, v in raw.items()
            if str(k).strip() and isinstance(v, bool)
        }
        return flags or None
    if isinstance(raw, Sequence) and not isinstance(raw, str | bytes):
        return _str_list(raw) or None
    return None


def _match_token_table(
    haystacks: Sequence[str], table: Sequence[tuple[tuple[str, ...], str]]
) -> str | None:
    for tokens, modality in table:
        if any(tok in text for text in haystacks for tok in tokens):
            return modality
    return None


def _entry_task_name(entry: Mapping[str, Any]) -> str:
    task = entry.get("task")
    if isinstance(task, Mapping):
        return str(task.get("name") or "").strip()
    if isinstance(task, str):
        return task.strip()
    return ""


def extract_compact_model_metadata(entry: Mapping[str, Any]) -> dict[str, Any]:
    """Extract compact vendor-agnostic modality fields from one ``/models`` item."""
    arch = entry.get("architecture")
    arch_map = arch if isinstance(arch, Mapping) else {}
    meta: dict[str, Any] = {}
    if modality := str(arch_map.get("modality") or entry.get("modality") or "").strip().lower():
        meta["modality"] = modality
    if in_mods := _str_list(arch_map.get("input_modalities") or entry.get("input_modalities")):
        meta["input_modalities"] = in_mods
    if out_mods := _str_list(arch_map.get("output_modalities") or entry.get("output_modalities")):
        meta["output_modalities"] = out_mods
    methods = _str_list(
        entry.get("supportedGenerationMethods") or entry.get("supported_generation_methods")
    )
    if methods:
        meta["supported_generation_methods"] = methods
    if endpoints := _str_list(entry.get("endpoints")):
        meta["endpoints"] = endpoints
    raw_type = str(entry.get("type") or entry.get("model_type") or "").strip().lower()
    if raw_type and raw_type not in _GENERIC_TYPES:
        meta["type"] = raw_type
    if task_name := _entry_task_name(entry):
        meta["task_name"] = task_name.lower()
        meta.setdefault("type", task_name.lower())
    if (caps := _compact_capabilities(entry.get("capabilities"))) is not None:
        meta["capabilities"] = caps
    return meta


def _classify_endpoints(endpoints: Sequence[str]) -> str | None:
    if not endpoints:
        return None
    if any(tok in ep for ep in endpoints for tok in _CHAT_ENDPOINTS):
        return "chat"
    return _match_token_table(endpoints, _ENDPOINT_MODALITIES)


def _classify_methods(methods: Sequence[str]) -> str | None:
    if not methods:
        return None
    if any(tok in m for m in methods for tok in _CHAT_METHODS):
        return "chat"
    return _match_token_table(methods, _METHOD_MODALITIES)


def _parse_io_sets(meta: Mapping[str, Any]) -> tuple[set[str], set[str], str]:
    in_mods = set(_str_list(meta.get("input_modalities")))
    out_mods = set(_str_list(meta.get("output_modalities")))
    mod_str = str(meta.get("modality") or "").strip().lower()
    if "->" in mod_str:
        left, right = mod_str.split("->", 1)
        in_mods.update(p.strip() for p in left.split("+") if p.strip())
        out_mods.update(p.strip() for p in right.split("+") if p.strip())
        return in_mods, out_mods, ""
    return in_mods, out_mods, mod_str


def _classify_io_modalities(meta: Mapping[str, Any]) -> str | None:
    in_mods, out_mods, standalone = _parse_io_sets(meta)
    if standalone and (matched := _match_token_table([standalone], _TYPE_MODALITIES)):
        return matched
    if not out_mods:
        return None
    if "text" not in out_mods:
        return _match_token_table(sorted(out_mods), _OUTPUT_MODALITIES)
    return "audio_stt" if in_mods == {"audio"} and out_mods == {"text"} else None


def _classify_capabilities(caps: Any) -> str | None:
    if isinstance(caps, Mapping):
        chat_flag = caps.get("chat") if "chat" in caps else caps.get("chat_completions")
        if chat_flag is True:
            return "chat"
        enabled = [k for k, v in caps.items() if v is True]
        return _match_token_table(enabled, _TYPE_MODALITIES)
    if isinstance(caps, list) and caps:
        if any(c in _CHAT_CAPABILITIES for c in caps):
            return "chat"
        return _match_token_table(caps, _TYPE_MODALITIES)
    return None


def _classify_type_or_capabilities(meta: Mapping[str, Any]) -> str | None:
    raw_type = str(meta.get("type") or "").strip().lower()
    if raw_type in {"chat", "chat_completions", "conversational"}:
        return "chat"
    if raw_type and (matched := _match_token_table([raw_type], _TYPE_MODALITIES)):
        return matched
    return _classify_capabilities(meta.get("capabilities"))


def classify_modality_from_metadata(metadata: Mapping[str, Any] | None) -> str | None:
    """Classify a model's modality strictly from structured provider ``/models`` metadata."""
    if not isinstance(metadata, Mapping) or not metadata:
        return None
    normalized = (
        extract_compact_model_metadata(metadata)
        if "architecture" in metadata
        or "supportedGenerationMethods" in metadata
        or "task" in metadata
        else metadata
    )
    if not normalized:
        return None
    task_name = str(normalized.get("task_name") or "").strip().lower()
    if task_mod := _TASK_NAME_MODALITIES.get(task_name):
        return task_mod
    results = (
        _classify_endpoints(_str_list(normalized.get("endpoints"))),
        _classify_methods(_str_list(normalized.get("supported_generation_methods"))),
        _classify_io_modalities(normalized),
        _classify_type_or_capabilities(normalized),
    )
    for result in results:
        if result is not None and result != "chat":
            return result
    return "chat" if "chat" in results else None


def _candidate_profile_paths(catalogs_dir: Path | None) -> list[Path]:
    paths: list[Path] = []
    if catalogs_dir is not None:
        paths.append(catalogs_dir / "onboarding_profiles.json")
    paths.append(Path("catalogs/onboarding_profiles.json"))
    return paths


def load_non_chat_modality_patterns(catalogs_dir: Path | None = None) -> dict[str, str]:
    """Load declarative ``non_chat_modality_patterns`` from ``onboarding_profiles.json``."""
    for path in _candidate_profile_paths(catalogs_dir):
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
    return dict(FALLBACK_NON_CHAT_MODALITY_PATTERNS)


def load_non_chat_model_patterns(catalogs_dir: Path | None = None) -> tuple[str, ...]:
    """Load declarative ``non_chat_model_patterns`` from ``catalogs/onboarding_profiles.json``."""
    for path in _candidate_profile_paths(catalogs_dir):
        payload, err = load_catalog_payload(path)
        if err is None and isinstance(payload, Mapping):
            raw = payload.get("non_chat_model_patterns")
            if isinstance(raw, list) and raw:
                cleaned = tuple(str(item).strip().lower() for item in raw if str(item).strip())
                if cleaned:
                    return cleaned
    return FALLBACK_NON_CHAT_PATTERNS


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


def _load_profile_pattern_list(
    key: str, fallback: tuple[str, ...], catalogs_dir: Path | None = None
) -> tuple[str, ...]:
    for path in _candidate_profile_paths(catalogs_dir):
        payload, err = load_catalog_payload(path)
        if err is None and isinstance(payload, Mapping):
            raw = payload.get(key)
            if isinstance(raw, list) and raw:
                cleaned = tuple(str(item).strip().lower() for item in raw if str(item).strip())
                if cleaned:
                    return cleaned
    return fallback


def load_access_gate_error_patterns(catalogs_dir: Path | None = None) -> tuple[str, ...]:
    """Load declarative ``access_gate_error_patterns`` from ``onboarding_profiles.json``."""
    return _load_profile_pattern_list(
        "access_gate_error_patterns", FALLBACK_ACCESS_GATE_PATTERNS, catalogs_dir
    )


def _extract_resilience_patterns(payload: Any) -> list[str]:
    entries = payload.get("resilience") if isinstance(payload, Mapping) else None
    if not isinstance(entries, list):
        return []
    found: list[str] = []
    for entry in entries:
        pol = entry.get("runtime_exclusion_policy") if isinstance(entry, Mapping) else None
        raw = pol.get("non_chat_api_error_patterns") if isinstance(pol, Mapping) else None
        if isinstance(raw, list):
            found.extend(str(item).strip().lower() for item in raw if str(item).strip())
    return found


def _load_resilience_exclusion_patterns(catalogs_dir: Path | None = None) -> tuple[str, ...]:
    candidates = [
        *([catalogs_dir / "resilience.json"] if catalogs_dir is not None else []),
        Path("catalogs/resilience.json"),
    ]
    for path in candidates:
        if not path.is_file():
            continue
        payload, err = load_catalog_payload(path)
        if err is None and (found := _extract_resilience_patterns(payload)):
            return tuple(dict.fromkeys(found))
    return ()


def load_non_chat_endpoint_error_patterns(catalogs_dir: Path | None = None) -> tuple[str, ...]:
    """Load declarative runtime exclusion patterns from ``resilience.json`` and profiles."""
    res_pats = _load_resilience_exclusion_patterns(catalogs_dir)
    prof_pats = _load_profile_pattern_list("non_chat_endpoint_error_patterns", (), catalogs_dir)
    merged = tuple(dict.fromkeys((*res_pats, *prof_pats)))
    return merged or FALLBACK_NON_CHAT_ENDPOINT_PATTERNS


def is_access_gate_error(
    text: str,
    *,
    patterns: Sequence[str] | None = None,
    catalogs_dir: Path | None = None,
) -> bool:
    """Return True when ``text`` matches provider terms-acceptance or org-access-gate patterns."""
    lowered = text.lower()
    active = (
        tuple(str(p).strip().lower() for p in patterns if str(p).strip())
        if patterns is not None
        else load_access_gate_error_patterns(catalogs_dir)
    )
    return any(marker in lowered for marker in active)


def is_non_chat_endpoint_error(
    text: str,
    *,
    patterns: Sequence[str] | None = None,
    catalogs_dir: Path | None = None,
) -> bool:
    """Return True when ``text`` matches runtime non-chat modality mismatch error patterns."""
    lowered = text.lower()
    active = (
        tuple(str(p).strip().lower() for p in patterns if str(p).strip())
        if patterns is not None
        else load_non_chat_endpoint_error_patterns(catalogs_dir)
    )
    return any(marker in lowered for marker in active)


__all__ = [
    "FALLBACK_ACCESS_GATE_PATTERNS",
    "FALLBACK_NON_CHAT_ENDPOINT_PATTERNS",
    "FALLBACK_NON_CHAT_MODALITY_PATTERNS",
    "FALLBACK_NON_CHAT_PATTERNS",
    "classify_modality_from_metadata",
    "classify_model_modality",
    "extract_compact_model_metadata",
    "is_access_gate_error",
    "is_chat_capable_model",
    "is_non_chat_endpoint_error",
    "load_access_gate_error_patterns",
    "load_non_chat_endpoint_error_patterns",
    "load_non_chat_modality_patterns",
    "load_non_chat_model_patterns",
    "normalize_legacy_non_chat_patterns",
    "normalize_modality_patterns",
]
