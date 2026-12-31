"""Catalog admission policy loader and three-scope fault classifier."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adapters.quota_engine.classifier_rules import (
    HTTP_PAYMENT_REQUIRED,
    TIER_UNAVAILABLE_RE,
    strip_urls,
)
from adapters.quota_parts.policy import DEFAULT_RESILIENCE_CATALOG_PATH

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _default_timeout_rate_threshold() -> float:
    doc = json.loads((_REPO_ROOT / DEFAULT_RESILIENCE_CATALOG_PATH).read_text(encoding="utf-8"))
    for entry in doc.get("resilience", ()):
        if isinstance(entry, Mapping) and str(entry.get("status") or "") == "active":
            pol = entry.get("admission_policy")
            if isinstance(pol, Mapping) and isinstance(
                pol.get("timeout_rate_degrade_threshold"), int | float
            ):
                return float(pol["timeout_rate_degrade_threshold"])
    raise ValueError("missing declarative admission_policy.timeout_rate_degrade_threshold")


_VARIANT_FAULT_CLASSES: frozenset[str] = frozenset(
    {
        "UPSTREAM_MODEL_DEPRECATED",
        "SKIPPED_BY_MODALITY",
        "UPSTREAM_ACCESS_GATE",
        "SKIPPED_VARIANT_QUARANTINED",
    }
)
_POOL_FAULT_CLASSES: frozenset[str] = frozenset({"SKIPPED_POOL_COOLING", "BILLING_REQUIRED"})
_TIMEOUT_FAULT_CLASSES: frozenset[str] = frozenset({"SKIPPED_SLOT_TIMEOUT_COOLING"})
_VARIANT_STATUS_CODES: frozenset[int] = frozenset({404, 410})
_POOL_STATUS_CODES: frozenset[int] = frozenset({402, 429})
_HTTP_TOO_MANY_REQUESTS = 429
_VARIANT_CLIENT_CODES: frozenset[int] = frozenset({400, 422})
_SINGLE_MODEL_429_MARKERS: tuple[str, ...] = (
    "per-model rate limit",
    "per model rate limit",
    "model rate limit",
    "model is temporarily rate-limited",
    "model is currently rate-limited",
    "model is currently rate limited",
    "model is temporarily rate limited",
    "upstream model rate limit",
    "model capacity exceeded",
    "this model is overloaded",
    "model is overloaded",
    "try another model",
    "rate limit for this model",
    "rate-limited for this model",
)
_SINGLE_MODEL_400_MARKERS: tuple[str, ...] = (
    "does not support tools",
    "tool calling is not supported",
    "tools are not supported",
    "not supported by this model",
    "not supported for this model",
    "unsupported modality",
    "does not support vision",
    "does not support images",
    "does not support audio",
    "does not support json_schema",
    "does not support structured output",
    "incompatible with this model",
    "modality not supported",
)
_HARD_BILLING_MARKERS: tuple[str, ...] = (
    "insufficient balance",
    "no resource package",
    "please recharge",
    "billing_not_active",
)
_SOFT_BILLING_BOILERPLATE_MARKERS: tuple[str, ...] = (
    "insufficient_quota",
    "check your plan and billing",
    "billing details",
)
BILLING_EXHAUSTION_MARKERS: tuple[str, ...] = (
    *_HARD_BILLING_MARKERS,
    *_SOFT_BILLING_BOILERPLATE_MARKERS,
)
_RATE_LIMIT_OR_FREE_QUOTA_RE = re.compile(
    r"rate[\s_-]*limit|free[\s_-]*tier|requests per|tokens per|per minute|per day|"
    r"\b(?:rpm|tpm|otpm|rpd|tpd)\b|retry in|limit\s*[:=]\s*[1-9]",
    re.IGNORECASE,
)


def is_billing_exhaustion_error(detail: str | None, *, status_code: int | None = None) -> bool:
    """Return True when non-URL error prose signals billing or balance exhaustion."""
    if not isinstance(detail, str) or not detail.strip():
        return False
    if status_code == HTTP_PAYMENT_REQUIRED:
        return True
    prose = strip_urls(detail).lower()
    if TIER_UNAVAILABLE_RE.search(prose) or any(m in prose for m in _HARD_BILLING_MARKERS):
        return True
    if any(m in prose for m in _SOFT_BILLING_BOILERPLATE_MARKERS):
        return not _RATE_LIMIT_OR_FREE_QUOTA_RE.search(prose)
    return False


@dataclass(frozen=True)
class AdmissionPolicy:
    """Catalog-driven telemetry admission, re-probe decay, and rolling timeout bounds."""

    hard_cooldown_gate: bool = True
    reprobe_max_in_flight: int = 1
    single_429_max_lockout_seconds: float = 300.0
    multi_429_max_lockout_seconds: float = 900.0
    daily_quota_reprobe_interval_seconds: float = 1800.0
    daily_header_min_seconds: float = 3600.0
    stale_header_grace_seconds: float = 60.0
    rolling_window_size: int = 20
    timeout_rate_degrade_threshold: float = field(default_factory=_default_timeout_rate_threshold)
    p95_timeout_headroom_multiplier: float = 1.5
    min_adaptive_timeout_seconds: float = 15.0
    max_adaptive_timeout_seconds: float = 180.0
    max_timeout_backoff_seconds: float = 60.0
    timeout_backoff_min_streak: int = 2
    variant_quarantine_ttl_seconds: float = 86400.0
    maintain_recency_window_seconds: float = 86400.0
    maintain_min_recent_failures: int = 2


class _AdmissionPolicyCache:
    """In-process cache for the active resilience ``admission_policy`` block."""

    policy: AdmissionPolicy | None = None
    ready: bool = False


def _pos_float(raw: Mapping[str, Any], key: str, default: float, *, floor: float = 0.0) -> float:
    val = raw.get(key)
    if isinstance(val, int | float) and not isinstance(val, bool) and float(val) >= floor:
        return float(val)
    return default


def _pos_int(raw: Mapping[str, Any], key: str, default: int, *, floor: int = 1) -> int:
    val = raw.get(key)
    if isinstance(val, int) and not isinstance(val, bool) and val >= floor:
        return val
    return default


def _unit_float(raw: Mapping[str, Any], key: str, default: float) -> float:
    val = raw.get(key)
    if isinstance(val, int | float) and not isinstance(val, bool) and 0.0 <= float(val) <= 1.0:
        return float(val)
    return default


_FLOAT_POLICY_FIELDS: tuple[tuple[str, float, float], ...] = (
    ("single_429_max_lockout_seconds", 300.0, 1.0),
    ("multi_429_max_lockout_seconds", 900.0, 1.0),
    ("daily_quota_reprobe_interval_seconds", 1800.0, 1.0),
    ("daily_header_min_seconds", 3600.0, 1.0),
    ("stale_header_grace_seconds", 60.0, 0.0),
    ("p95_timeout_headroom_multiplier", 1.5, 1.0),
    ("min_adaptive_timeout_seconds", 15.0, 1.0),
    ("max_adaptive_timeout_seconds", 180.0, 1.0),
    ("max_timeout_backoff_seconds", 60.0, 1.0),
    ("variant_quarantine_ttl_seconds", 86400.0, 1.0),
    ("maintain_recency_window_seconds", 86400.0, 60.0),
)
_INT_POLICY_FIELDS: tuple[tuple[str, int], ...] = (
    ("reprobe_max_in_flight", 1),
    ("rolling_window_size", 20),
    ("timeout_backoff_min_streak", 2),
    ("maintain_min_recent_failures", 2),
)


def admission_policy_from_catalog(catalog: Mapping[str, Any] | None) -> AdmissionPolicy:
    """Parse ``admission_policy`` from a loaded ``catalogs/resilience.json`` mapping."""
    entries = catalog.get("resilience") if isinstance(catalog, Mapping) else None
    if not isinstance(entries, list):
        return AdmissionPolicy()
    for entry in entries:
        if not isinstance(entry, Mapping) or str(entry.get("status") or "") != "active":
            continue
        raw = entry.get("admission_policy")
        if not isinstance(raw, Mapping):
            continue
        kwargs: dict[str, Any] = {
            "hard_cooldown_gate": bool(raw.get("hard_cooldown_gate", True)),
            "timeout_rate_degrade_threshold": _unit_float(
                raw, "timeout_rate_degrade_threshold", _default_timeout_rate_threshold()
            ),
        }
        for key, default, floor in _FLOAT_POLICY_FIELDS:
            kwargs[key] = _pos_float(raw, key, default, floor=floor)
        for key, default in _INT_POLICY_FIELDS:
            kwargs[key] = _pos_int(raw, key, default)
        return AdmissionPolicy(**kwargs)
    return AdmissionPolicy()


def load_admission_policy(
    path: Path = DEFAULT_RESILIENCE_CATALOG_PATH, *, use_cache: bool = True
) -> AdmissionPolicy:
    """Load the active catalog ``AdmissionPolicy`` with in-process caching."""
    if use_cache and _AdmissionPolicyCache.ready and path == DEFAULT_RESILIENCE_CATALOG_PATH:
        return _AdmissionPolicyCache.policy or AdmissionPolicy()
    parsed: Any = None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        parsed = None
    policy = admission_policy_from_catalog(parsed if isinstance(parsed, Mapping) else None)
    if use_cache and path == DEFAULT_RESILIENCE_CATALOG_PATH:
        _AdmissionPolicyCache.policy = policy
        _AdmissionPolicyCache.ready = True
    return policy


def clear_admission_policy_cache() -> None:
    """Clear the cached catalog ``AdmissionPolicy``."""
    _AdmissionPolicyCache.policy = None
    _AdmissionPolicyCache.ready = False


def is_single_model_rate_limit(error_detail: str | None) -> bool:
    """Return True when a 429 body explicitly indicates a single-model limit rather than a pool."""
    if not isinstance(error_detail, str) or not error_detail.strip():
        return False
    lowered = error_detail.lower()
    return any(marker in lowered for marker in _SINGLE_MODEL_429_MARKERS)


def is_single_model_client_incompatibility(error_detail: str | None) -> bool:
    """Return True when a 400/422 body signals single-model modality or tool incompatibility."""
    if not isinstance(error_detail, str) or not error_detail.strip():
        return False
    lowered = error_detail.lower()
    return any(marker in lowered for marker in _SINGLE_MODEL_400_MARKERS)


def classify_fault_scope(  # noqa: PLR0913
    *,
    status_code: int | None = None,
    failure_reason: str | None = None,
    fault_class: str | None = None,
    error_detail: str | None = None,
    fault_scope: str | None = None,
    dead_model: bool = False,
    rate_limited: bool = False,
    billing_required: bool = False,
    timed_out: bool = False,
    is_variant: bool = False,
) -> str | None:
    """Classify one fault into ``variant``, ``pool``, ``timeout``, or ``None``."""
    if str(fault_scope or "").strip().lower() == "variant":
        return "variant"
    fc = str(fault_class or "").strip().upper()
    reason = str(failure_reason or "").strip().lower()
    detail = str(error_detail or "").strip()
    is_billing = (
        billing_required
        or reason in {"billing_required", "billing_tier_unavailable"}
        or fc == "BILLING_REQUIRED"
        or is_billing_exhaustion_error(detail, status_code=status_code)
    )
    if is_billing and is_variant:
        return "variant"
    non_chat = False
    if detail:
        from adapters.model_check_parts.fault_classification import (  # noqa: PLC0415
            is_non_chat_endpoint_error,
        )

        non_chat = is_non_chat_endpoint_error(detail)
    single_model_429 = (
        rate_limited or status_code == _HTTP_TOO_MANY_REQUESTS
    ) and is_single_model_rate_limit(detail)
    single_model_400 = (
        status_code in _VARIANT_CLIENT_CODES or status_code is None
    ) and is_single_model_client_incompatibility(detail)
    if (
        dead_model
        or fc in _VARIANT_FAULT_CLASSES
        or reason in {"skipped_by_modality", "access_gated", "skipped_variant_quarantined"}
        or status_code in _VARIANT_STATUS_CODES
        or non_chat
        or single_model_429
        or single_model_400
        or (
            status_code in _VARIANT_CLIENT_CODES
            and reason
            in {"http_400", "http_400_bad_request", "http_404", "http_404_not_found", "http_422"}
        )
    ):
        return "variant"
    if (
        rate_limited
        or is_billing
        or fc in _POOL_FAULT_CLASSES
        or status_code in _POOL_STATUS_CODES
        or reason
        in {
            "rate_limit_exceeded",
            "billing_required",
            "billing_tier_unavailable",
            "skipped_pool_cooling",
        }
    ):
        return "pool"
    if (
        timed_out
        or fc in _TIMEOUT_FAULT_CLASSES
        or reason in {"provider_timeout", "request_timeout", "skipped_slot_timeout_cooling"}
    ):
        return "timeout"
    return None


def resolve_outcome_fault_scope(  # noqa: PLR0913
    slot_entry: Mapping[str, Any],
    *,
    effective_upstream: str,
    succeeded: bool,
    status_code: int | None = None,
    failure_reason: str | None = None,
    fault_class: str | None = None,
    error_detail: str | None = None,
    fault_scope: str | None = None,
    dead_model: bool = False,
    rate_limited: bool = False,
    billing_required: bool = False,
    timed_out: bool = False,
) -> tuple[str | None, str]:
    """Return ``(scope, quarantine_fault_class)`` for one completed or failed call."""
    if succeeded:
        return None, ""
    base_up = str(slot_entry.get("upstream_model") or "").strip().lower()
    eff_up = effective_upstream.strip().lower()
    is_variant = bool(eff_up and base_up and eff_up != base_up)
    is_billing = (
        billing_required
        or str(failure_reason or "").strip().lower()
        in {"billing_required", "billing_tier_unavailable"}
        or is_billing_exhaustion_error(error_detail, status_code=status_code)
    )
    scope = classify_fault_scope(
        status_code=status_code,
        failure_reason=failure_reason,
        fault_class=fault_class,
        error_detail=error_detail,
        fault_scope=fault_scope,
        dead_model=dead_model,
        rate_limited=rate_limited,
        billing_required=is_billing,
        timed_out=timed_out,
        is_variant=is_variant,
    )
    q_fc = "BILLING_REQUIRED" if is_billing else str(fault_class or "UPSTREAM_MODEL_DEPRECATED")
    return scope, q_fc


__all__ = [
    "BILLING_EXHAUSTION_MARKERS",
    "AdmissionPolicy",
    "admission_policy_from_catalog",
    "classify_fault_scope",
    "clear_admission_policy_cache",
    "is_billing_exhaustion_error",
    "is_single_model_client_incompatibility",
    "is_single_model_rate_limit",
    "load_admission_policy",
    "resolve_outcome_fault_scope",
]
