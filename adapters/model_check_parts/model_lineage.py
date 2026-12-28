"""Declarative canonical model-lineage normalization separating lineage from runtime host."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.quota_parts.buckets import is_loopback_endpoint
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

DEFAULT_LINEAGE_POLICY_PATH = Path("catalogs/eval_benchmarks.json")

_DEFAULT_HOST_TIER_SUFFIXES: tuple[str, ...] = (
    "latest",
    "free",
    "exacto",
    "nitro",
    "floor",
    "online",
    "beta",
    "preview",
    "exp",
    "extended",
    "thinking",
    "cloud",
)
_DEFAULT_TUNING_SUFFIXES: tuple[str, ...] = (
    "instruct",
    "it",
    "chat",
    "base",
    "hf",
    "qat",
    "turbo",
    "fp8",
    "fp16",
    "bf16",
    "int4",
    "int8",
    "awq",
    "gptq",
    "gguf",
    "ggml",
)
_DEFAULT_QUANT_PATTERNS: tuple[str, ...] = (
    r"^i?q[0-9]+(?:_[a-z0-9]+)*$",
    r"^f(?:p)?(?:4|8|16|32)$",
    r"^bf16$",
)
_DEFAULT_DATE_PATTERNS: tuple[str, ...] = (
    r"^(?:19|20)[0-9]{6}$",
    r"^(?:0[1-9]|1[0-2])-(?:19|20)[0-9]{2}$",
    r"^(?:19|20)[0-9]{2}-(?:0[1-9]|1[0-2])(?:-[0-3][0-9])?$",
    r"^(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01])$",
)
_DEFAULT_LOCAL_PREFIXES: tuple[str, ...] = ("local", "workstation")
_LOCAL_RUNTIME_PROVIDERS: frozenset[str] = frozenset(
    {"local", "local_gpu", "local_cpu", "ollama", "vllm", "llama_cpp", "lm_studio"}
)
_LETTER_DIGIT_RE = re.compile(r"([a-z])([0-9])")


@dataclass(frozen=True)
class ModelLineagePolicy:
    """Declarative suffix, quantization, and host-prefix rules loaded from catalogs."""

    namespace_separator: str = "/"
    host_tier_suffixes: frozenset[str] = frozenset(_DEFAULT_HOST_TIER_SUFFIXES)
    tuning_suffix_tokens: frozenset[str] = frozenset(_DEFAULT_TUNING_SUFFIXES)
    quantization_patterns: tuple[re.Pattern[str], ...] = tuple(
        re.compile(pat, re.IGNORECASE) for pat in _DEFAULT_QUANT_PATTERNS
    )
    date_suffix_patterns: tuple[re.Pattern[str], ...] = tuple(
        re.compile(pat, re.IGNORECASE) for pat in _DEFAULT_DATE_PATTERNS
    )
    local_provider_prefixes: tuple[str, ...] = _DEFAULT_LOCAL_PREFIXES


def _str_tuple(raw: Any, fallback: Sequence[str]) -> tuple[str, ...]:
    if isinstance(raw, list) and raw:
        cleaned = tuple(str(item).strip().lower() for item in raw if str(item).strip())
        if cleaned:
            return cleaned
    return tuple(fallback)


def _compile_patterns(raw: Any, fallback: Sequence[str]) -> tuple[re.Pattern[str], ...]:
    compiled: list[re.Pattern[str]] = []
    for pat in _str_tuple(raw, fallback):
        try:
            compiled.append(re.compile(pat, re.IGNORECASE))
        except re.error:
            continue
    return tuple(compiled) or tuple(re.compile(p, re.IGNORECASE) for p in fallback)


def load_model_lineage_policy(
    path: Path = DEFAULT_LINEAGE_POLICY_PATH,
    *,
    catalog: Mapping[str, Any] | None = None,
) -> ModelLineagePolicy:
    """Load declarative ``model_lineage_policy`` from catalogs with generic fallbacks."""
    doc = catalog
    if doc is None:
        loaded, err = load_catalog_payload(path)
        doc = loaded if err is None and isinstance(loaded, Mapping) else {}
    raw = doc.get("model_lineage_policy") if isinstance(doc, Mapping) else None
    if not isinstance(raw, Mapping):
        return ModelLineagePolicy()
    sep = str(raw.get("namespace_separator") or "/").strip() or "/"
    return ModelLineagePolicy(
        namespace_separator=sep,
        host_tier_suffixes=frozenset(
            _str_tuple(raw.get("host_tier_suffixes"), _DEFAULT_HOST_TIER_SUFFIXES)
        ),
        tuning_suffix_tokens=frozenset(
            _str_tuple(raw.get("tuning_suffix_tokens"), _DEFAULT_TUNING_SUFFIXES)
        ),
        quantization_patterns=_compile_patterns(
            raw.get("quantization_patterns"), _DEFAULT_QUANT_PATTERNS
        ),
        date_suffix_patterns=_compile_patterns(
            raw.get("date_suffix_patterns"), _DEFAULT_DATE_PATTERNS
        ),
        local_provider_prefixes=_str_tuple(
            raw.get("local_provider_prefixes"), _DEFAULT_LOCAL_PREFIXES
        ),
    )


def _strip_trailing_date(text: str, patterns: Sequence[re.Pattern[str]]) -> str:
    cleaned = text.strip("-")
    for pat in patterns:
        raw_pat = pat.pattern.lstrip("^").rstrip("$")
        cleaned = re.sub(rf"[-_:](?:{raw_pat})$", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip("-_:")


def _is_ignorable_suffix_token(token: str, pol: ModelLineagePolicy) -> bool:
    if token in pol.host_tier_suffixes or token in pol.tuning_suffix_tokens:
        return True
    if any(pat.fullmatch(token) for pat in pol.quantization_patterns):
        return True
    return any(pat.fullmatch(token) for pat in pol.date_suffix_patterns)


def normalize_model_lineage(
    upstream_model: str | None,
    *,
    explicit_lineage: str | None = None,
    policy: ModelLineagePolicy | None = None,
) -> str:
    """Normalize an upstream model tag/ID into a host-agnostic canonical model lineage."""
    pol = policy or load_model_lineage_policy()
    raw = (explicit_lineage or upstream_model or "").strip()
    if not raw:
        return ""
    if pol.namespace_separator in raw:
        raw = raw.rsplit(pol.namespace_separator, 1)[-1].strip()
    lowered = _strip_trailing_date(raw.lower(), pol.date_suffix_patterns)
    tokens = [tok for tok in re.split(r"[:\-\s]+", lowered) if tok]
    while len(tokens) > 1 and _is_ignorable_suffix_token(tokens[-1], pol):
        tokens.pop()
    normalized_parts: list[str] = []
    for tok in tokens:
        expanded = _LETTER_DIGIT_RE.sub(r"\1-\2", tok.replace("_", "-"))
        normalized_parts.extend(part for part in expanded.split("-") if part)
    while len(normalized_parts) > 1 and _is_ignorable_suffix_token(normalized_parts[-1], pol):
        normalized_parts.pop()
    return "-".join(normalized_parts)


def is_same_model_lineage(
    left_upstream: str | None,
    right_upstream: str | None,
    *,
    policy: ModelLineagePolicy | None = None,
) -> bool:
    """Return True when two upstream model IDs normalize to the same non-empty lineage."""
    pol = policy or load_model_lineage_policy()
    left = normalize_model_lineage(left_upstream, policy=pol)
    right = normalize_model_lineage(right_upstream, policy=pol)
    return bool(left and right and left == right)


def resolve_slot_lineage(
    model: Mapping[str, Any] | None,
    *,
    upstream_override: str | None = None,
    default_upstreams: Mapping[str, str] | None = None,
    policy: ModelLineagePolicy | None = None,
) -> str:
    """Resolve canonical lineage for a catalog slot with optional runtime override."""
    entry = model if isinstance(model, Mapping) else {}
    explicit = str(entry.get("model_lineage") or "").strip() or None
    slot_id = str(entry.get("model_id") or "").strip()
    upstream = (
        (upstream_override or "").strip()
        or str(entry.get("upstream_model") or "").strip()
        or str((default_upstreams or {}).get(slot_id) or "").strip()
    )
    return normalize_model_lineage(upstream or None, explicit_lineage=explicit, policy=policy)


def is_local_runtime_host(
    provider: str | None,
    *,
    slot_id: str | None = None,
    endpoint_url: str | None = None,
    policy: ModelLineagePolicy | None = None,
) -> bool:
    """Return True when provider, slot_id, or endpoint_url denotes a local runtime host."""
    pol = policy or load_model_lineage_policy()
    ep = (endpoint_url or "").strip()
    if ep and is_loopback_endpoint(ep):
        return True
    prov = (provider or "").strip().lower()
    if not ep and prov in _LOCAL_RUNTIME_PROVIDERS:
        return True
    sid = (slot_id or "").strip().lower()
    return any(
        prov.startswith(prefix) or sid.startswith(f"{prefix}_")
        for prefix in pol.local_provider_prefixes
    )


def canonical_provider_key(
    provider: str | None,
    *,
    slot_id: str | None = None,
    endpoint_url: str | None = None,
    policy: ModelLineagePolicy | None = None,
) -> str:
    """Map local/loopback runtimes to ``local_gpu`` and normalize cloud provider names."""
    if is_local_runtime_host(provider, slot_id=slot_id, endpoint_url=endpoint_url, policy=policy):
        return "local_gpu"
    prov = (provider or "").strip().lower()
    return prov if prov and prov != "unspecified" else ""


def derive_runtime_host(
    provider: str | None,
    *,
    slot_id: str | None = None,
    endpoint_url: str | None = None,
    policy: ModelLineagePolicy | None = None,
) -> str:
    """Classify runtime host unifying loopback/local runtimes under ``local_gpu``."""
    if is_local_runtime_host(provider, slot_id=slot_id, endpoint_url=endpoint_url, policy=policy):
        return "local_gpu"
    prov = (provider or "").strip().lower()
    return prov if prov and prov != "unspecified" else "cloud_unknown"


__all__ = [
    "DEFAULT_LINEAGE_POLICY_PATH",
    "ModelLineagePolicy",
    "canonical_provider_key",
    "derive_runtime_host",
    "is_local_runtime_host",
    "is_same_model_lineage",
    "load_model_lineage_policy",
    "normalize_model_lineage",
    "resolve_slot_lineage",
]
