"""Pure model-slot synthesis and provider-aware shard selection for ``onboard-model``."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib import parse as urllib_parse

from adapters.contracts import parse_secret_ref
from adapters.quota_engine.compat_bridge import is_provider_per_model

from .model_onboard_shards import select_target_model_shard

_SLUG_RE = re.compile(r"[^a-z0-9]+")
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
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})
_LOCAL_BOUNDS: dict[str, Any] = {
    "context_window": 32768,
    "max_input_tokens": 28672,
    "max_output_tokens": 4096,
    "context_tier": "medium",
    "supports_prompt_caching": False,
    "latency_p95_ms": 2200,
    "rpm_limit": None,
    "tpm_limit": None,
    "timeout_seconds": 90,
    "quota_policy": {
        "daily_token_limit": 0,
        "monthly_budget_usd": 0.0,
        "daily_request_limit": 0,
        "quota_source": "local_tracker",
    },
}
_CLOUD_BOUNDS: dict[str, Any] = {
    "context_window": 128000,
    "max_input_tokens": 119808,
    "max_output_tokens": 8192,
    "context_tier": "large",
    "supports_prompt_caching": True,
    "latency_p95_ms": 1800,
    "rpm_limit": 30,
    "tpm_limit": 200000,
    "timeout_seconds": 60,
    "quota_policy": {
        "daily_token_limit": 1000000,
        "monthly_budget_usd": 0.0,
        "daily_request_limit": 500,
        "quota_source": "provider_header",
    },
}


@dataclass(frozen=True)
class ModelOnboardRequest:
    """Parameters for one ``adapters.cli onboard-model`` execution."""

    provider: str
    upstream_model: str
    slot_id: str | None = None
    endpoint_url: str | None = None
    secret_ref: str | None = None
    secret_backend: str | None = None
    privacy_tier: str | None = None
    tier: str | None = None
    apply: bool = False
    workspace_root: Path = Path(".")
    analytics_db_path: Path | str | None = None
    eval_priors_override: Mapping[str, Any] | None = None


def _slugify(raw: str) -> str:
    return _SLUG_RE.sub("_", raw.strip().lower()).strip("_")


def _clean_opt(val: Any) -> str | None:
    return val.strip() if isinstance(val, str) and val.strip() else None


def is_local_onboard_request(req: ModelOnboardRequest) -> bool:
    """Return True when ``req`` targets a local loopback or local-provider inference slot."""
    ep = _clean_opt(req.endpoint_url) or ""
    host = (urllib_parse.urlsplit(ep).hostname or "").lower() if ep else ""
    return (
        (_clean_opt(req.privacy_tier) or "").lower() == "local_only"
        or (_clean_opt(req.tier) or "").lower() == "local"
        or req.provider.strip().lower() in _LOCAL_PROVIDERS
        or host in _LOOPBACK_HOSTS
    )


def _slug_parts(raw: str) -> list[str]:
    return [part for part in _slugify(raw).split("_") if part]


def _trim_prefix_parts(model_parts: list[str], prov_parts: list[str], *, prefix: str) -> list[str]:
    parts = list(model_parts)
    while len(parts) > 1 and parts[0] == prefix:
        parts.pop(0)
    if prov_parts and len(parts) > len(prov_parts) and parts[: len(prov_parts)] == prov_parts:
        return parts[len(prov_parts) :]
    if prov_parts and len(parts) > 1 and parts[0] in {prov_parts[0], prov_parts[-1]}:
        return parts[1:]
    return parts


def _derive_slot_id(req: ModelOnboardRequest, *, is_local: bool) -> str:
    if explicit := _clean_opt(req.slot_id):
        return explicit
    prefix = "local" if is_local else "cloud"
    prov_parts = _trim_prefix_parts(_slug_parts(req.provider), [], prefix=prefix)
    raw_up = req.upstream_model.strip()
    if raw_up.lower().startswith("models/"):
        raw_up = raw_up[len("models/") :].strip()
    model_parts = _slug_parts(raw_up)
    if is_local:
        cleaned = _trim_prefix_parts(model_parts, [], prefix="local")
        body = "_".join([] if cleaned == ["local"] else cleaned) or "_".join(prov_parts) or "slot"
        return f"local_{body}"
    cleaned_model = _trim_prefix_parts(model_parts, prov_parts, prefix="cloud")
    combined = [*prov_parts, *([] if cleaned_model == ["cloud"] else cleaned_model)]
    return f"cloud_{'_'.join(combined)}" if combined else "cloud_slot"


def _align_secret_ref_backend(secret_ref: str | None, secret_backend: str | None) -> str | None:
    ref, backend = _clean_opt(secret_ref), _clean_opt(secret_backend)
    if ref is None or backend is None:
        return ref
    try:
        parsed = parse_secret_ref(ref)
    except ValueError:
        return ref
    return f"secret://{backend}/{parsed.scope}/{parsed.key_name}"


def _select_same_provider_sibling(
    existing_models: Sequence[Mapping[str, Any]], provider: str
) -> Mapping[str, Any] | None:
    target = provider.strip().lower()
    matches = [
        e
        for e in existing_models
        if isinstance(e, Mapping) and str(e.get("provider") or "").strip().lower() == target
    ]
    if not matches:
        return None
    rank = {"active": 0, "planned": 1, "paused": 2}
    matches.sort(key=lambda e: rank.get(str(e.get("status") or "").strip().lower(), 3))
    return matches[0]


def _resolve_adapter_type(prov: str, sibling: Mapping[str, Any] | None, *, is_local: bool) -> str:
    if is_local:
        if prov == "vllm":
            return "vllm"
        return (
            "ollama"
            if prov in {"ollama", "local_gpu", "local_cpu", "local"}
            else "openai_compatible"
        )
    return (_clean_opt(sibling.get("adapter_type")) if sibling else None) or "openai_compatible"


def _resolve_transport_defaults(
    req: ModelOnboardRequest, sibling: Mapping[str, Any] | None, *, is_local: bool
) -> tuple[str | None, str | None, str]:
    prov = req.provider.strip().lower()
    ep = _clean_opt(req.endpoint_url) or (
        _clean_opt(sibling.get("endpoint_url")) if sibling else None
    )
    if ep is None and is_local:
        ep = "http://localhost:8000/v1" if prov == "vllm" else "http://localhost:11434/v1"
    sref = _clean_opt(req.secret_ref)
    if sref is None and not is_local:
        backend = _clean_opt(req.secret_backend)
        sib_ref = _clean_opt(sibling.get("secret_ref")) if sibling else None
        prov_key = _slugify(prov) or "provider"
        sref = (
            _align_secret_ref_backend(sib_ref, backend)
            if sib_ref is not None
            else f"secret://{backend or 'local_env'}/workspace/{prov_key}_api_key"
        )
    return ep, sref, _resolve_adapter_type(prov, sibling, is_local=is_local)


def _build_eval_priors(override: Mapping[str, Any] | None) -> dict[str, Any]:
    priors: dict[str, Any] = {
        "schema_adherence_rate": 0.9,
        "gate_pass_rate": 0.85,
        "sample_count": 0,
        "last_evaluated_at": None,
    }
    if not isinstance(override, Mapping):
        return priors
    if isinstance(override.get("gate_pass_rate"), int | float):
        priors["gate_pass_rate"] = round(min(1.0, max(0.0, float(override["gate_pass_rate"]))), 4)
    if isinstance(override.get("sample_count"), int):
        priors["sample_count"] = max(0, int(override["sample_count"]))
    if override.get("last_evaluated_at") is not None:
        priors["last_evaluated_at"] = _clean_opt(override.get("last_evaluated_at"))
    return priors


def _slot_profile_bounds(
    *, is_local: bool, tier: str, eval_priors_override: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    base = _LOCAL_BOUNDS if is_local else _CLOUD_BOUNDS
    return {
        "supports_structured_outputs": True,
        "supports_tool_calling": True,
        "supports_vision": False,
        "supports_streaming": True,
        "reasoning_effort": "medium" if tier == "reasoning" else "low",
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "cost_per_1m_cached_input": 0.0,
        "rl_prior_weight": 0.55,
        "temperature": 0.0,
        "top_p": 1.0,
        "stop_sequences": [],
        "capabilities": ["code_generation", "json_schema_strict", "compact_handoff"],
        "eval_priors": _build_eval_priors(eval_priors_override),
        **{k: (dict(v) if isinstance(v, Mapping) else v) for k, v in base.items()},
    }


def _inherit_quota_and_headers(entry: dict[str, Any], sibling: Mapping[str, Any]) -> None:
    if isinstance(sibling.get("quota_policy"), Mapping):
        entry["quota_policy"] = dict(sibling["quota_policy"])
    for key in ("rpm_limit", "tpm_limit"):
        if sibling.get(key) is not None:
            entry[key] = sibling[key]
    if isinstance(sibling.get("default_headers"), Mapping):
        entry["default_headers"] = {**entry["default_headers"], **dict(sibling["default_headers"])}


def _apply_sibling_inheritance(
    entry: dict[str, Any],
    sibling: Mapping[str, Any] | None,
    *,
    slot_id: str,
    secret_backend: str | None,
) -> None:
    if not isinstance(sibling, Mapping):
        return
    if (pool_key := _clean_opt(sibling.get("quota_pool_key"))) and not is_provider_per_model(
        str(entry.get("provider") or "")
    ):
        entry["quota_pool_key"] = pool_key
    if bucket_key := _clean_opt(sibling.get("quota_bucket_key")):
        sib_id = _clean_opt(sibling.get("model_id"))
        entry["quota_bucket_key"] = (
            bucket_key.replace(sib_id, slot_id) if sib_id and sib_id in bucket_key else bucket_key
        )
    if disc_url := _clean_opt(sibling.get("models_discovery_url")):
        entry["models_discovery_url"] = disc_url
    if isinstance(sibling.get("endpoint_secret_vars"), Mapping):
        entry["endpoint_secret_vars"] = {
            str(k): (_align_secret_ref_backend(str(v), secret_backend) or str(v))
            for k, v in sibling["endpoint_secret_vars"].items()
        }
    _inherit_quota_and_headers(entry, sibling)


def _delegation_for_tier(tier: str) -> str:
    if tier == "fast":
        return "routine_local"
    return "complex_reasoning" if tier == "reasoning" else "standard_balanced"


def synthesize_model_entry(
    req: ModelOnboardRequest, existing_models: Sequence[Mapping[str, Any]]
) -> tuple[dict[str, Any], bool]:
    """Synthesize a Draft 2020-12 model catalog entry from CLI flags and sibling defaults."""
    is_local = is_local_onboard_request(req)
    prov, upstream = req.provider.strip(), req.upstream_model.strip()
    slot_id = _derive_slot_id(req, is_local=is_local)
    sibling = _select_same_provider_sibling(existing_models, prov)
    existing_ids = {
        str(e.get("model_id") or "").strip() for e in existing_models if isinstance(e, Mapping)
    }
    endpoint_url, secret_ref, adapter_type = _resolve_transport_defaults(
        req, sibling, is_local=is_local
    )
    privacy_tier = _clean_opt(req.privacy_tier) or (
        "local_only" if is_local else "cloud_zero_retention"
    )
    tier = _clean_opt(req.tier) or ("local" if is_local else "balanced")
    fallback = (
        ["local_gpu_default"]
        if "local_gpu_default" in existing_ids and slot_id != "local_gpu_default"
        else []
    )
    entry: dict[str, Any] = {
        "model_id": slot_id,
        "provider": prov,
        "adapter_type": adapter_type,
        "endpoint_url": endpoint_url,
        "upstream_model": upstream,
        "api_path": "/chat/completions",
        "health_paths": ["/v1/models", "/api/tags"] if adapter_type == "ollama" else ["/models"],
        "auth_header": None if is_local else "Authorization",
        "auth_scheme": None if is_local else "Bearer",
        "user_agent": "mprovenAI/0.1.0 (catalog-transport)",
        "default_headers": {"Accept": "application/json"},
        "fallback_chain": fallback,
        **_slot_profile_bounds(
            is_local=is_local, tier=tier, eval_priors_override=req.eval_priors_override
        ),
        "tier": tier,
        "privacy_tier": privacy_tier,
        "allowed_harness_types": ["dev", "prod", "review", "council"],
        "secret_ref": secret_ref,
        "delegation_tier": _delegation_for_tier(tier),
        "schema_maturity": "provisional",
        "status": "active",
        "description": (
            f"Selectable {prov} slot targeting upstream model {upstream} onboarded with "
            "normalized capability labels and onboarding profile."
        ),
    }
    _apply_sibling_inheritance(
        entry, sibling, slot_id=slot_id, secret_backend=_clean_opt(req.secret_backend)
    )
    return entry, is_local


__all__ = [
    "ModelOnboardRequest",
    "is_local_onboard_request",
    "select_target_model_shard",
    "synthesize_model_entry",
]
