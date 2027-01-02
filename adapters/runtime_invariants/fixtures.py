"""Shared synthetic fixtures and isolated environment helpers for runtime invariant checks."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.contracts import SecretResolver, SecretValue
from adapters.quota import QuotaGovernor, load_active_aimd_policy, reset_shared_governor
from adapters.quota_engine.catalog import load_provider_quotas_catalog
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_engine.sqlite_store import RuntimeStateStore
from adapters.transport import HttpTransportResponse

_SCRUB_ENV_KEYS: tuple[str, ...] = (
    "MPROVENAI_LOCAL_MODEL",
    "MPROVENAI_LOCAL_ENDPOINT",
    "BW_SESSION",
    "MPROVEN_RUNTIME_STATE_DB_PATH",
    "MPROVEN_QUOTA_STATE_PATH",
    "MPROVEN_MODEL_WATCHLIST_PATH",
)

APPROVED_VERDICT_JSON = json.dumps(
    {
        "verdict": "approved",
        "agreed": True,
        "mismatches": [],
        "unverified_claims": [],
        "scope_violations": [],
        "blocking_gate_ids": [],
        "confidence": 0.95,
        "plain_english_summary": "Draft aligns with all requirements.",
    }
)

MINI_BENCHMARKS: dict[str, Any] = {
    "suites": [{"suite_id": "synth_inv_suite", "domain": "synth", "status": "active"}],
    "cases": [
        {
            "case_id": "synth_inv_case_1",
            "suite_id": "synth_inv_suite",
            "split": "dev",
            "status": "active",
            "step_name": "eval_synth_inv_1",
            "prompt": "Return compact status JSON.",
            "input_text": "Synthetic status check.",
            "checker_prompt": "Audit draft alignment.",
            "rubric": {
                "checks": [{"check_id": "has_ready", "grader": "regex", "pattern": "ready"}]
            },
        }
    ],
}


class _VirtualClock:
    """Thread-safe virtual clock/sleeper edge for zero-wall-sleep offline invariant runs."""

    def __init__(self) -> None:
        self._offset = 0.0
        self._lock = threading.Lock()

    def now(self) -> float:
        with self._lock:
            return time.time() + self._offset

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            with self._lock:
                self._offset += float(seconds)


@contextlib.contextmanager
def isolated_runtime_env() -> Iterator[None]:
    """Scrub live env vars, pin SQLite to ``:memory:``, isolate watchlist, use virtual clock."""
    saved = {k: os.environ.get(k) for k in _SCRUB_ENV_KEYS}
    vclock = _VirtualClock()
    with tempfile.TemporaryDirectory() as tmp_dir:
        try:
            for k in _SCRUB_ENV_KEYS:
                os.environ.pop(k, None)
            os.environ["MPROVEN_RUNTIME_STATE_DB_PATH"] = ":memory:"
            os.environ["MPROVEN_MODEL_WATCHLIST_PATH"] = str(
                Path(tmp_dir) / "absent_watchlist.json"
            )
            reset_shared_governor(
                QuotaGovernor(
                    load_active_aimd_policy(),
                    state_path=None,
                    clock=vclock.now,
                    sleeper=vclock.sleep,
                    trickle_enabled=False,
                )
            )
            yield
        finally:
            reset_shared_governor(None)
            for k, prev in saved.items():
                if prev is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = prev


class MemorySecretResolver(SecretResolver):
    """Offline in-memory secret backend for synthetic invariant verification."""

    def __init__(self, adapter_id: str, values: Mapping[str, str]) -> None:
        self._adapter_id = adapter_id
        self._values = dict(values)
        self.resolved_refs: list[str] = []

    @property
    def adapter_id(self) -> str:
        return self._adapter_id

    def supports_environment(self, _environment: str) -> bool:
        return True

    def resolve(self, secret_ref: str, *, environment: str = "local") -> SecretValue:
        del environment
        self.resolved_refs.append(secret_ref)
        if secret_ref not in self._values:
            raise KeyError(f"missing synthetic secret {secret_ref}")
        return SecretValue(self._values[secret_ref], ref=secret_ref)


def synth_cloud_slot(  # noqa: PLR0913
    slot_id: str,
    *,
    provider: str = "synth_cloud_a",
    endpoint_url: str = "https://synth-cloud.invalid/v1",
    upstream_model: str = "synth-org/synth-beta-70b",
    secret_ref: str | None = None,
    endpoint_secret_vars: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build a synthetic cloud slot entry without live provider or model identifiers."""
    entry: dict[str, Any] = {
        "model_id": slot_id,
        "slot_kind": "concrete",
        "adapter_type": "openai_compatible",
        "provider": provider,
        "endpoint_url": endpoint_url,
        "upstream_model": upstream_model,
        "api_path": "/chat/completions",
        "max_output_tokens": 512,
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "privacy_tier": "cloud_zero_retention",
        "context_window": 32768,
        "capabilities": ["reasoning", "json"],
        "status": "active",
    }
    if secret_ref is not None:
        entry["secret_ref"] = secret_ref
    if endpoint_secret_vars is not None:
        entry["endpoint_secret_vars"] = dict(endpoint_secret_vars)
    return entry


def synth_local_slot(slot_id: str, upstream_model: str) -> dict[str, Any]:
    """Build a synthetic local GPU slot entry without live model identifiers."""
    return {
        "model_id": slot_id,
        "slot_kind": "concrete",
        "adapter_type": "openai_compatible",
        "provider": "local_gpu",
        "endpoint_url": "http://localhost:11434/v1",
        "upstream_model": upstream_model,
        "api_path": "/chat/completions",
        "max_output_tokens": 512,
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "privacy_tier": "local_only",
        "context_window": 32768,
        "capabilities": ["reasoning", "json"],
        "status": "active",
    }


def synth_secrets_catalog() -> dict[str, Any]:
    """Build a minimal active secrets catalog for synthetic invariant checks."""
    ad = {"status": "active", "allowed_environments": ["local"]}
    return {
        "adapters": [
            {"id": "bitwarden", "preference_rank": 1, **ad},
            {"id": "os_keyring", "preference_rank": 2, **ad},
            {"id": "local_env", "preference_rank": 3, **ad},
        ]
    }


def synth_quota_catalog_payload() -> dict[str, Any]:
    """Build a synthetic ProviderQuotasCatalog payload covering all quota shapes."""
    return {
        "schema_maturity": "provisional",
        "scarcity_policy": {
            "scarce_rpd_ceiling": 100,
            "utilization_ramp_hours_before_reset": 4.0,
            "interactive_reserve_ratio": 0.2,
            "default_upstream_burst_cooldown_seconds": 120,
        },
        "offline_drain_policy": {
            "default_wake_buffer_minutes": 15,
            "default_max_cost_usd": 0.0,
            "allow_post_reset_budget_by_default": False,
            "default_modes": ["calibrate", "work", "mixed"],
            "max_consecutive_infra_errors_per_model": 2,
        },
        "providers": [
            {
                "provider_id": "synth_cloud_a",
                "tier": "free",
                "limit_scope": "per_model",
                "count_failed_requests_against_quota": False,
                "reset_timezone": "UTC",
                "account_windows": [],
                "model_default_windows": [
                    {
                        "window_name": "rpd",
                        "metric": "requests",
                        "limit": 500,
                        "reset_policy": "calendar_midnight_tz",
                        "timezone": "UTC",
                    }
                ],
                "status": "active",
            },
            {
                "provider_id": "synth_router",
                "tier": "free",
                "limit_scope": "hybrid",
                "count_failed_requests_against_quota": False,
                "reset_timezone": "UTC",
                "account_windows": [
                    {
                        "window_name": "free_rpd",
                        "metric": "requests",
                        "limit": 500,
                        "reset_policy": "calendar_midnight_tz",
                        "timezone": "UTC",
                    }
                ],
                "model_default_windows": [],
                "free_model_id_patterns": [":free", "synth_router/free"],
                "status": "active",
            },
            {
                "provider_id": "synth_per_model",
                "tier": "free",
                "limit_scope": "per_model",
                "count_failed_requests_against_quota": False,
                "reset_timezone": "UTC",
                "account_windows": [],
                "model_default_windows": [
                    {
                        "window_name": "rpd",
                        "metric": "requests",
                        "limit": 1000,
                        "reset_policy": "calendar_midnight_tz",
                        "timezone": "UTC",
                    }
                ],
                "status": "active",
            },
            {
                "provider_id": "synth_neurons",
                "tier": "free",
                "limit_scope": "account_wide",
                "count_failed_requests_against_quota": False,
                "reset_timezone": "UTC",
                "account_windows": [
                    {
                        "window_name": "daily_neurons",
                        "metric": "neurons",
                        "limit": 10000,
                        "reset_policy": "calendar_midnight_tz",
                        "timezone": "UTC",
                    }
                ],
                "model_default_windows": [],
                "status": "active",
            },
            {
                "provider_id": "synth_blocked",
                "tier": "free",
                "limit_scope": "per_model",
                "count_failed_requests_against_quota": False,
                "reset_timezone": "UTC",
                "account_windows": [],
                "model_default_windows": [
                    {
                        "window_name": "rpd",
                        "metric": "requests",
                        "limit": 500,
                        "reset_policy": "calendar_midnight_tz",
                        "timezone": "UTC",
                    }
                ],
                "status": "active",
            },
        ],
    }


def make_memory_engine(now: datetime | None = None) -> tuple[UnifiedQuotaEngine, RuntimeStateStore]:
    """Create a fresh in-memory ``UnifiedQuotaEngine`` backed by ``:memory:`` SQLite."""
    ts = now or datetime(2026, 12, 31, 22, 0, 0, tzinfo=UTC)
    store = RuntimeStateStore(db_path=":memory:")
    cat = load_provider_quotas_catalog(payload=synth_quota_catalog_payload())
    return UnifiedQuotaEngine(catalog=cat, store=store, clock=lambda: ts), store


def make_ok_chat_response(
    content: str, *, prompt_tokens: int = 16, comp_tokens: int = 12
) -> HttpTransportResponse:
    """Return a synthetic HTTP 200 OpenAI-compatible chat completion response."""
    payload = {
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": comp_tokens},
    }
    return HttpTransportResponse(200, json.dumps(payload), {"Content-Type": "application/json"}, 8)


def make_models_probe_response(model_ids: tuple[str, ...]) -> HttpTransportResponse:
    """Return a synthetic HTTP 200 ``/v1/models`` probe response."""
    body = {"data": [{"id": mid} for mid in model_ids]}
    return HttpTransportResponse(200, json.dumps(body), {"Content-Type": "application/json"}, 4)


def synth_eval_runtime_catalogs() -> dict[str, Any]:
    """Return bounded pre-loaded synthetic catalogs avoiding redundant disk reloads."""
    return {
        "benchmarks_catalog": MINI_BENCHMARKS,
        "roles_catalog": {
            "roles": [
                {
                    "role_id": "synth_worker",
                    "status": "active",
                    "description": "Synthetic worker role for offline runtime invariant checks.",
                }
            ]
        },
        "skills_catalog": {
            "skills": [
                {
                    "skill_id": "synth-compact-check",
                    "is_core": False,
                    "status": "active",
                    "applies_to_harnesses": ["dev"],
                    "steps": ["eval"],
                    "description": "Emit compact ready JSON output.",
                }
            ]
        },
        "routers_catalog": {"routers": []},
        "model_capabilities": {"model_capabilities": []},
        "onboarding_profiles": {"profiles": []},
    }


__all__ = [
    "APPROVED_VERDICT_JSON",
    "MINI_BENCHMARKS",
    "MemorySecretResolver",
    "isolated_runtime_env",
    "make_memory_engine",
    "make_models_probe_response",
    "make_ok_chat_response",
    "synth_cloud_slot",
    "synth_eval_runtime_catalogs",
    "synth_local_slot",
    "synth_quota_catalog_payload",
    "synth_secrets_catalog",
]
