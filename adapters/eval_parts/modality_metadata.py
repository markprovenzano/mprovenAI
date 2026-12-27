"""Vendor-agnostic provider ``/models`` metadata extraction and modality classification."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

_GENERIC_TYPES: frozenset[str] = frozenset({"", "model", "llm", "foundation_model"})
_CHAT_ENDPOINTS: tuple[str, ...] = ("/chat/completions", "chat/completions", "messages", "chat")
_CHAT_METHODS: tuple[str, ...] = ("generatecontent", "chat", "bidi")
_CHAT_CAPABILITIES: frozenset[str] = frozenset({"chat", "chat_completions", "text_generation"})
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


__all__ = [
    "classify_modality_from_metadata",
    "extract_compact_model_metadata",
]
