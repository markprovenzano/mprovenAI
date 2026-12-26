"""Pure model-slot synthesis and target-shard selection for ``adapters.cli onboard-model``."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib import parse as urllib_parse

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
_SHARD_HEADROOM_LINES = 620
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
    privacy_tier: str | None = None
    tier: str | None = None
    apply: bool = False
    workspace_root: Path = Path(".")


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


def _derive_slot_id(req: ModelOnboardRequest, *, is_local: bool) -> str:
    if explicit := _clean_opt(req.slot_id):
        return explicit
    prov_slug, model_slug = _slugify(req.provider), _slugify(req.upstream_model)
    prefix = "local" if is_local else "cloud"
    if not is_local and prov_slug and not model_slug.startswith(prov_slug):
        return f"{prefix}_{prov_slug}_{model_slug}"
    return f"{prefix}_{model_slug or prov_slug or 'slot'}"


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
        sref = (_clean_opt(sibling.get("secret_ref")) if sibling else None) or (
            f"secret://local_env/workspace/{_slugify(prov) or 'provider'}_api_key"
        )
    if is_local:
        if prov == "vllm":
            adapter_type = "vllm"
        elif prov in {"ollama", "local_gpu", "local_cpu", "local"}:
            adapter_type = "ollama"
        else:
            adapter_type = "openai_compatible"
    else:
        sib_adapter = _clean_opt(sibling.get("adapter_type")) if sibling else None
        adapter_type = sib_adapter or "openai_compatible"
    return ep, sref, adapter_type


def _slot_profile_bounds(*, is_local: bool, tier: str) -> dict[str, Any]:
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
        "eval_priors": {
            "schema_adherence_rate": 0.9,
            "gate_pass_rate": 0.85,
            "sample_count": 0,
            "last_evaluated_at": None,
        },
        **{k: (dict(v) if isinstance(v, Mapping) else v) for k, v in base.items()},
    }


def _slot_auth_and_health(*, is_local: bool, adapter_type: str) -> dict[str, Any]:
    return {
        "api_path": "/chat/completions",
        "health_paths": ["/v1/models", "/api/tags"] if adapter_type == "ollama" else ["/models"],
        "auth_header": None if is_local else "Authorization",
        "auth_scheme": None if is_local else "Bearer",
        "user_agent": "mprovenAI/0.1.0 (catalog-transport)",
        "default_headers": {"Accept": "application/json"},
    }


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
    sibling = next(
        (
            e
            for e in existing_models
            if str(e.get("provider") or "").strip().lower() == prov.lower()
        ),
        None,
    )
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
        **_slot_auth_and_health(is_local=is_local, adapter_type=adapter_type),
        "fallback_chain": fallback,
        **_slot_profile_bounds(is_local=is_local, tier=tier),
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
    if sibling and isinstance(sibling.get("endpoint_secret_vars"), Mapping):
        entry["endpoint_secret_vars"] = dict(sibling["endpoint_secret_vars"])
    return entry, is_local


def select_target_model_shard(workspace: Path, *, is_local: bool) -> Path:
    """Choose an existing ``catalogs/models/`` shard with line-cap headroom."""
    models_dir = workspace / "catalogs" / "models"
    if not models_dir.is_dir():
        return workspace / "catalogs" / "models.json"
    preferred = (
        ("02_workstation_and_direct_slots.json", "01_core_slots.json", "99_planned_candidates.json")
        if is_local
        else (
            "03_cloud_provider_slots.json",
            "04_nvidia_nim_candidate_slots.json",
            "02_workstation_and_direct_slots.json",
        )
    )
    for name in preferred:
        candidate = models_dir / name
        if (
            candidate.is_file()
            and len(candidate.read_text(encoding="utf-8").splitlines()) <= _SHARD_HEADROOM_LINES
        ):
            return candidate
    existing = sorted(models_dir.glob("*.json"))
    return existing[-1] if existing else (models_dir / "99_planned_candidates.json")


__all__ = [
    "ModelOnboardRequest",
    "is_local_onboard_request",
    "select_target_model_shard",
    "synthesize_model_entry",
]
