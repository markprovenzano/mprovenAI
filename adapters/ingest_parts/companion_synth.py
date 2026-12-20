"""Pure deterministic synthesis of model companion records for catalog ingestion."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib import parse as urllib_parse

_LOCAL_ADAPTER_TYPES: frozenset[str] = frozenset({"ollama", "vllm", "local_subprocess"})
_LOCAL_PROVIDERS: frozenset[str] = frozenset(
    {
        "local",
        "local_gpu",
        "local_cpu",
        "ollama",
        "vllm",
        "llama_cpp",
        "lm_studio",
        "local_openai_compatible",
    }
)
_GENERIC_LOCAL_PROVIDERS: frozenset[str] = frozenset({"", "local", "local_gpu", "local_cpu"})
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})
_DEFAULT_LOCAL_PROBE_ENDPOINTS: tuple[str, ...] = (
    "http://localhost:11434/v1",
    "http://localhost:8080/v1",
    "http://localhost:1234/v1",
    "http://localhost:8000/v1",
)
_KNOWN_STRENGTH_CAPABILITIES: tuple[str, ...] = (
    "code_generation",
    "extended_reasoning",
    "long_context_synthesis",
    "adversarial_critique",
    "compact_handoff",
)
_ULTRA_FAST_LATENCY_MS = 1000
_FAST_LATENCY_MS = 1600
_BALANCED_LATENCY_MS = 3500
_LOW_COST_PER_1M_USD = 0.5
_STANDARD_COST_PER_1M_USD = 5.0


def _is_loopback_url(url: str) -> bool:
    """Return True when ``url`` targets a local loopback host."""
    cleaned = url.strip()
    if not cleaned:
        return False
    return (urllib_parse.urlsplit(cleaned).hostname or "").lower() in _LOOPBACK_HOSTS


def _is_local_model(entry: Mapping[str, Any]) -> bool:
    """Determine deterministically whether a model catalog entry targets local inference."""
    privacy_tier = str(entry.get("privacy_tier") or "").strip().lower()
    tier = str(entry.get("tier") or "").strip().lower()
    adapter_type = str(entry.get("adapter_type") or "").strip().lower()
    provider = str(entry.get("provider") or "").strip().lower()
    endpoint = str(entry.get("endpoint_url") or "").strip()
    return (
        privacy_tier == "local_only"
        or tier == "local"
        or adapter_type in _LOCAL_ADAPTER_TYPES
        or provider in _LOCAL_PROVIDERS
        or _is_loopback_url(endpoint)
    )


def _derive_runtime_class(entry: Mapping[str, Any], *, is_local: bool) -> str:
    """Map a model entry to one ``model_capabilities.json`` ``runtime_class`` enum value."""
    adapter_type = str(entry.get("adapter_type") or "").strip().lower()
    provider = str(entry.get("provider") or "").strip().lower()
    if is_local:
        if adapter_type == "ollama" or provider == "ollama":
            return "local_ollama"
        if adapter_type == "vllm" or provider == "vllm":
            return "local_vllm"
        return "local_openai_compatible"
    if adapter_type == "litellm" or provider == "litellm":
        return "cloud_routed"
    return "cloud_openai_compatible"


def _derive_provider_family(entry: Mapping[str, Any], *, runtime_class: str) -> str:
    """Derive a clean normalized ``provider_family`` string from runtime class and provider."""
    provider = str(entry.get("provider") or "").strip().lower()
    if runtime_class == "local_ollama":
        return "ollama"
    if runtime_class == "local_vllm":
        return "vllm"
    if runtime_class == "local_openai_compatible":
        return provider if provider not in _GENERIC_LOCAL_PROVIDERS else "local_openai_compatible"
    return provider or "openai_compatible_cloud"


def _clean_string_set(raw: Any) -> set[str]:
    """Normalize a list-like field into a set of trimmed lowercase strings."""
    if not isinstance(raw, list):
        return set()
    return {str(item).strip().lower() for item in raw if isinstance(item, str) and item.strip()}


def _derive_workflow_roles(entry: Mapping[str, Any]) -> list[str]:
    """Derive schema-valid ``workflow_roles`` from tier, delegation tier, and capabilities."""
    delegation = str(entry.get("delegation_tier") or "").strip().lower()
    tier = str(entry.get("tier") or "").strip().lower()
    context_tier = str(entry.get("context_tier") or "").strip().lower()
    reasoning = str(entry.get("reasoning_effort") or "").strip().lower()
    caps = _clean_string_set(entry.get("capabilities"))

    roles: list[str] = ["drafter"]
    if delegation == "routine_local" or tier == "fast" or "fast_classification" in caps:
        roles.append("routine_executor")
    if delegation == "standard_balanced" or tier in {"local", "balanced"}:
        roles.extend(["routine_executor", "code_reviewer"])
    if (
        delegation == "complex_reasoning"
        or tier == "reasoning"
        or reasoning == "high"
        or "extended_reasoning" in caps
    ):
        roles.extend(["mismatch_checker", "code_reviewer", "high_stakes_reasoner"])
    if (
        delegation == "extended_synthesis"
        or context_tier == "extended"
        or "long_context_synthesis" in caps
    ):
        roles.extend(["long_context_synthesizer", "mismatch_checker"])
    if "adversarial_critique" in caps:
        roles.append("mismatch_checker")
    if "code_generation" in caps:
        roles.append("code_reviewer")
    roles.append("fallback_responder")
    return list(dict.fromkeys(roles))


def _derive_strengths(entry: Mapping[str, Any], *, is_local: bool) -> list[str]:
    """Derive affirmative declarative ``strengths`` tags for a model slot."""
    caps = _clean_string_set(entry.get("capabilities"))
    tier = str(entry.get("tier") or "").strip().lower()
    adapter_type = str(entry.get("adapter_type") or "").strip().lower()
    latency = entry.get("latency_p95_ms")

    strengths: list[str] = []
    if is_local:
        strengths.append("private_local")
    if entry.get("supports_structured_outputs") is True:
        strengths.append("structured_json")
    if entry.get("supports_vision") is True:
        strengths.append("multimodal_vision")
    strengths.extend(cap for cap in _KNOWN_STRENGTH_CAPABILITIES if cap in caps)
    is_fast_latency = (
        isinstance(latency, int)
        and not isinstance(latency, bool)
        and latency <= _ULTRA_FAST_LATENCY_MS
    )
    if tier == "fast" or is_fast_latency:
        strengths.append("low_latency")
    if adapter_type == "openai_compatible" and not is_local:
        strengths.append("openai_compatible")
    return list(dict.fromkeys(strengths)) or ["general_purpose"]


def _derive_speed_tier(entry: Mapping[str, Any]) -> str:
    """Classify relative speed into ``ultra_fast``, ``fast``, ``balanced``, or ``deliberate``."""
    latency = entry.get("latency_p95_ms")
    if isinstance(latency, int) and not isinstance(latency, bool) and latency > 0:
        if latency <= _ULTRA_FAST_LATENCY_MS:
            return "ultra_fast"
        if latency <= _FAST_LATENCY_MS:
            return "fast"
        return "balanced" if latency <= _BALANCED_LATENCY_MS else "deliberate"
    tier = str(entry.get("tier") or "").strip().lower()
    delegation = str(entry.get("delegation_tier") or "").strip().lower()
    reasoning = str(entry.get("reasoning_effort") or "").strip().lower()
    if tier == "fast" or delegation == "routine_local":
        return "fast"
    if (
        tier == "reasoning"
        or delegation in {"complex_reasoning", "extended_synthesis"}
        or reasoning == "high"
    ):
        return "deliberate"
    return "balanced"


def _derive_cost_profile(entry: Mapping[str, Any], *, is_local: bool) -> str:
    """Classify relative token pricing into a valid ``cost_profile`` enum value."""
    if is_local:
        return "zero_local"
    raw_in = entry.get("cost_per_1m_input", 0.0)
    raw_out = entry.get("cost_per_1m_output", 0.0)
    total = (float(raw_in) if isinstance(raw_in, int | float) else 0.0) + (
        float(raw_out) if isinstance(raw_out, int | float) else 0.0
    )
    if total <= _LOW_COST_PER_1M_USD:
        return "free_tier_or_low_cost"
    return "standard_cloud" if total <= _STANDARD_COST_PER_1M_USD else "premium_cloud"


def _maturity(entry: Mapping[str, Any]) -> str:
    """Return a valid schema maturity label defaulting to ``provisional``."""
    raw = str(entry.get("schema_maturity") or "provisional").strip()
    return raw if raw in {"stable", "provisional"} else "provisional"


def _derive_probe_endpoints(endpoint_template: str | None, *, runtime_class: str) -> list[str]:
    """Build ordered deduplicated local loopback probe endpoints for a local model slot."""
    endpoints: list[str] = []
    if isinstance(endpoint_template, str) and endpoint_template.strip():
        endpoints.append(endpoint_template.strip())
    if runtime_class == "local_vllm":
        endpoints.append("http://localhost:8000/v1")
    else:
        endpoints.extend(_DEFAULT_LOCAL_PROBE_ENDPOINTS)
    return list(dict.fromkeys(endpoints))


def _local_runtime_hint(runtime_class: str) -> str:
    """Return affirmative local-endpoint setup guidance matching the runtime class."""
    if runtime_class == "local_ollama":
        return (
            "Start Ollama locally (ollama serve) or configure MPROVENAI_LOCAL_ENDPOINT, "
            "and confirm the upstream_model tag is loaded."
        )
    if runtime_class == "local_vllm":
        return (
            "Start a local vLLM OpenAI-compatible server and confirm the upstream_model "
            "identifier is served on the configured port."
        )
    return (
        "Start a local OpenAI-compatible inference server (such as Ollama, llama.cpp, "
        "LM Studio, or vLLM) and confirm the upstream_model is loaded."
    )


def synthesize_model_capability_record(entry: Mapping[str, Any]) -> dict[str, Any]:
    """Synthesize one schema-valid ``model_capabilities.json`` record from a model entry."""
    model_id = str(entry.get("model_id") or "").strip()
    is_local = _is_local_model(entry)
    runtime_class = _derive_runtime_class(entry, is_local=is_local)
    return {
        "model_id": model_id,
        "runtime_class": runtime_class,
        "provider_family": _derive_provider_family(entry, runtime_class=runtime_class),
        "workflow_roles": _derive_workflow_roles(entry),
        "strengths": _derive_strengths(entry, is_local=is_local),
        "speed_tier": _derive_speed_tier(entry),
        "cost_profile": _derive_cost_profile(entry, is_local=is_local),
        "schema_maturity": _maturity(entry),
    }


def synthesize_model_onboarding_profile(entry: Mapping[str, Any]) -> dict[str, Any]:
    """Synthesize one schema-valid ``onboarding_profiles.json`` record from a model entry."""
    model_id = str(entry.get("model_id") or "").strip()
    is_local = _is_local_model(entry)
    runtime_class = _derive_runtime_class(entry, is_local=is_local)
    raw_ep = str(entry.get("endpoint_url") or "").strip()
    raw_upstream = str(entry.get("upstream_model") or "").strip()
    raw_secret = str(entry.get("secret_ref") or "").strip()

    if is_local:
        default_ep = (
            "http://localhost:8000/v1"
            if runtime_class == "local_vllm"
            else "http://localhost:11434/v1"
        )
        endpoint_template = raw_ep or default_ep
        return {
            "profile_id": f"models:{model_id}",
            "entity_catalog": "models.json",
            "entity_id": model_id,
            "entity_kind": "model",
            "deployment_mode": "local_endpoint",
            "requires_api_key": bool(raw_secret),
            "endpoint_template": endpoint_template,
            "probe_endpoints": _derive_probe_endpoints(
                endpoint_template, runtime_class=runtime_class
            ),
            "default_upstream_model": raw_upstream or None,
            "local_runtime_hint": _local_runtime_hint(runtime_class),
            "schema_maturity": _maturity(entry),
            "status": "active",
        }

    deployment_mode = "cloud_routed" if runtime_class == "cloud_routed" else "cloud_direct"
    fallback_ep = (
        "https://<provider-or-proxy-host>/v1"
        if deployment_mode == "cloud_routed"
        else "https://<provider-endpoint>/v1"
    )
    return {
        "profile_id": f"models:{model_id}",
        "entity_catalog": "models.json",
        "entity_id": model_id,
        "entity_kind": "model",
        "deployment_mode": deployment_mode,
        "requires_api_key": True,
        "endpoint_template": raw_ep or fallback_ep,
        "default_upstream_model": raw_upstream or None,
        "local_runtime_hint": None,
        "schema_maturity": _maturity(entry),
        "status": "active",
    }


__all__ = [
    "synthesize_model_capability_record",
    "synthesize_model_onboarding_profile",
]
