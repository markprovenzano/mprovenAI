"""Public JSON feed parsers for Hugging Face Hub, Ollama Library, and OpenRouter."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from adapters.contracts import SecretResolver
from adapters.transport import HttpProbeCallable

from .trending_http import (
    DEFAULT_HF_SECRET_REF,
    DEFAULT_TRENDING_TIMEOUT_SECONDS,
    as_map,
    clean_tags,
    fetch_json_endpoint,
    redact_url,
    resolve_optional_hf_token,
    safe_float,
    safe_int,
    source_status,
)

# safety-invariant: bounded page size per public discovery endpoint
DEFAULT_TRENDING_SOURCE_LIMIT = 40
HUGGINGFACE_TRENDING_URL = (
    "https://huggingface.co/api/models"
    "?pipeline_tag=text-generation&sort=trendingScore&direction=-1&limit=40"
)
OLLAMA_LIBRARY_URL = "https://ollama.com/api/tags"
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"

_HTTP_AUTH_CODES = frozenset({401, 403})
_OPEN_WEIGHT_TOKENS: tuple[str, ...] = (
    "apache",
    "mit",
    "bsd",
    "gguf",
    "open-weight",
    "open_weight",
)
_HF_PIPELINE_TYPE_MAP: dict[str, tuple[str, str]] = {
    "text-generation": ("type", "chat"),
    "feature-extraction": ("type", "embedding"),
    "automatic-speech-recognition": ("task_name", "automatic speech recognition"),
}


def _hf_item_metadata(entry: Mapping[str, Any]) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    if pipeline_tag := str(entry.get("pipeline_tag") or "").strip().lower():
        key, val = _HF_PIPELINE_TYPE_MAP.get(pipeline_tag, ("type", pipeline_tag))
        meta[key] = val
    if (st := safe_float(as_map(entry.get("safetensors")).get("total"))) and st > 0:
        meta["safetensors_total"] = st
    lic = as_map(entry.get("cardData")).get("license")
    if isinstance(lic, str) and lic.strip():
        meta["license"] = lic.strip()
    return meta


def _parse_hf_item(entry: Mapping[str, Any], rank: int) -> dict[str, Any] | None:
    if entry.get("private") is True:
        return None
    if not (model_id := str(entry.get("id") or entry.get("modelId") or "").strip()):
        return None
    tags = clean_tags(entry.get("tags"))
    trending = round(max(0.0, safe_float(entry.get("trendingScore")) or 0.0), 4)
    is_gguf = any(t.lower() == "gguf" for t in tags) or "gguf" in model_id.lower()
    return {
        "source": "huggingface",
        "model_id": model_id,
        "display_name": model_id.rsplit("/", 1)[-1],
        "refs": [redact_url(f"https://huggingface.co/{model_id}")],
        "tags": tags,
        "metadata": _hf_item_metadata(entry),
        "source_rank": rank,
        "metrics": {
            "trending_score": trending,
            "downloads": safe_int(entry.get("downloads")),
            "likes": safe_int(entry.get("likes")),
            "is_gguf": is_gguf,
        },
    }


def fetch_huggingface_trending(  # noqa: PLR0913
    *,
    http_transport: HttpProbeCallable | None = None,
    secret_resolver: SecretResolver | None = None,
    preferred_secret_backend: str | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    environment: str = "local",
    timeout_seconds: int = DEFAULT_TRENDING_TIMEOUT_SECONDS,
    endpoint_url: str = HUGGINGFACE_TRENDING_URL,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch trending open-weight text-generation and GGUF models from Hugging Face Hub."""
    token, auth_mode, backend = resolve_optional_hf_token(
        secret_resolver=secret_resolver,
        preferred_secret_backend=preferred_secret_backend,
        secrets_catalog=secrets_catalog,
        environment=environment,
    )
    secrets = (token,) if token is not None else ()
    auth_hdrs = {"Authorization": f"Bearer {token.reveal().strip()}"} if token is not None else None
    payload, code, error = fetch_json_endpoint(
        endpoint_url,
        http_transport=http_transport,
        extra_headers=auth_hdrs,
        timeout_seconds=timeout_seconds,
        resolved_secrets=secrets,
    )
    if payload is None and token is not None and code in _HTTP_AUTH_CODES:
        auth_mode = "anonymous_fallback"
        payload, code, error = fetch_json_endpoint(
            endpoint_url,
            http_transport=http_transport,
            timeout_seconds=timeout_seconds,
            resolved_secrets=secrets,
        )
    if not isinstance(payload, list):
        return [], source_status(
            "huggingface",
            "unavailable",
            code,
            0,
            error or "unexpected Hugging Face response envelope",
            auth_mode=auth_mode,
            secret_backend=backend,
        )
    items = [
        parsed
        for idx, entry in enumerate(payload[:DEFAULT_TRENDING_SOURCE_LIMIT], start=1)
        if isinstance(entry, Mapping) and (parsed := _parse_hf_item(entry, idx))
    ]
    return items, source_status(
        "huggingface", "ok", code, len(items), auth_mode=auth_mode, secret_backend=backend
    )


def _extract_ollama_rows(payload: Any) -> list[Mapping[str, Any]] | None:
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, Mapping)]
    if isinstance(payload, Mapping):
        for key in ("models", "data", "tags"):
            if isinstance(raw := payload.get(key), list):
                return [row for row in raw if isinstance(row, Mapping)]
    return None


def _parse_ollama_item(entry: Mapping[str, Any], rank: int) -> dict[str, Any] | None:
    name = str(
        entry.get("name") or entry.get("model") or entry.get("slug") or entry.get("id") or ""
    ).strip()
    if not name:
        return None
    details = as_map(entry.get("details"))
    meta = {
        k: v
        for k, v in (
            ("parameter_size", str(details.get("parameter_size") or "").strip()),
            ("family", str(details.get("family") or "").strip()),
        )
        if v
    }
    return {
        "source": "ollama",
        "model_id": name,
        "display_name": name,
        "refs": [redact_url(f"ollama:{name}")],
        "tags": clean_tags(entry.get("tags")),
        "metadata": meta,
        "source_rank": rank,
        "metrics": {"pulls": safe_int(entry.get("pulls") or entry.get("downloads"))},
    }


def fetch_ollama_library(
    *,
    http_transport: HttpProbeCallable | None = None,
    timeout_seconds: int = DEFAULT_TRENDING_TIMEOUT_SECONDS,
    endpoint_url: str = OLLAMA_LIBRARY_URL,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch Ollama Library public tags feed with graceful non-fatal skip on errors."""
    payload, code, error = fetch_json_endpoint(
        endpoint_url, http_transport=http_transport, timeout_seconds=timeout_seconds
    )
    rows = _extract_ollama_rows(payload) if payload is not None else None
    if rows is None:
        return [], source_status(
            "ollama", "skipped", code, 0, error or "Ollama Library listing unavailable"
        )
    items = [
        parsed
        for idx, entry in enumerate(rows[:DEFAULT_TRENDING_SOURCE_LIMIT], start=1)
        if (parsed := _parse_ollama_item(entry, idx))
    ]
    return items, source_status("ollama", "ok", code, len(items))


def _is_open_or_free_openrouter(entry: Mapping[str, Any]) -> tuple[bool, bool]:
    model_id = str(entry.get("id") or "").strip().lower()
    pricing = as_map(entry.get("pricing"))
    p_cost, c_cost = safe_float(pricing.get("prompt")), safe_float(pricing.get("completion"))
    is_free = model_id.endswith(":free") or (p_cost == 0.0 and c_cost == 0.0)
    hf_id = str(entry.get("hugging_face_id") or "").strip()
    meta_text = f"{entry.get('license') or ''} {' '.join(clean_tags(entry.get('tags')))}".lower()
    has_tok = any(tok in meta_text for tok in _OPEN_WEIGHT_TOKENS)
    return is_free, bool(
        hf_id or entry.get("open_weight") or entry.get("is_open_weight") or has_tok
    )


def _parse_openrouter_item(entry: Mapping[str, Any], rank: int) -> dict[str, Any] | None:
    if not (model_id := str(entry.get("id") or "").strip()):
        return None
    is_free, is_open = _is_open_or_free_openrouter(entry)
    if not (is_free or is_open):
        return None
    hf_id = str(entry.get("hugging_face_id") or "").strip()
    refs = [redact_url(f"openrouter:{model_id}")]
    if hf_id:
        refs.append(redact_url(f"https://huggingface.co/{hf_id}"))
    meta: dict[str, Any] = {}
    if isinstance(entry.get("architecture"), Mapping):
        meta["architecture"] = dict(entry["architecture"])
    if isinstance(entry.get("context_length"), int) and entry["context_length"] > 0:
        meta["context_length"] = entry["context_length"]
    return {
        "source": "openrouter",
        "model_id": hf_id or model_id,
        "display_name": str(entry.get("name") or model_id).strip(),
        "refs": refs,
        "tags": ["open_weight"] if is_open else ["zero_cost"],
        "metadata": meta,
        "source_rank": rank,
        "metrics": {
            "created": safe_int(entry.get("created")),
            "zero_cost": is_free,
            "open_weight": is_open,
        },
    }


def fetch_openrouter_models(
    *,
    http_transport: HttpProbeCallable | None = None,
    timeout_seconds: int = DEFAULT_TRENDING_TIMEOUT_SECONDS,
    endpoint_url: str = OPENROUTER_MODELS_URL,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch public OpenRouter models filtered cleanly to open-weight or zero-cost releases."""
    payload, code, error = fetch_json_endpoint(
        endpoint_url, http_transport=http_transport, timeout_seconds=timeout_seconds
    )
    rows: list[Any] | None = (
        payload["data"]
        if isinstance(payload, Mapping) and isinstance(payload.get("data"), list)
        else (payload if isinstance(payload, list) else None)
    )
    if rows is None:
        return [], source_status(
            "openrouter", "unavailable", code, 0, error or "unexpected OpenRouter response envelope"
        )
    items = [
        parsed
        for idx, entry in enumerate(rows, start=1)
        if isinstance(entry, Mapping) and (parsed := _parse_openrouter_item(entry, idx))
    ]
    items.sort(key=lambda row: (-int(row["metrics"].get("created") or 0), row["source_rank"]))
    trimmed = items[:DEFAULT_TRENDING_SOURCE_LIMIT]
    for new_rank, item in enumerate(trimmed, start=1):
        item["source_rank"] = new_rank
    return trimmed, source_status("openrouter", "ok", code, len(trimmed))


__all__ = [
    "DEFAULT_HF_SECRET_REF",
    "DEFAULT_TRENDING_SOURCE_LIMIT",
    "DEFAULT_TRENDING_TIMEOUT_SECONDS",
    "HUGGINGFACE_TRENDING_URL",
    "OLLAMA_LIBRARY_URL",
    "OPENROUTER_MODELS_URL",
    "fetch_huggingface_trending",
    "fetch_ollama_library",
    "fetch_openrouter_models",
    "resolve_optional_hf_token",
]
