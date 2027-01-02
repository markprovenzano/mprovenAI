"""Catalog admission policy loader and three-scope fault classifier."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adapters.quota_parts.compute_cloud_policy import (
    BILLING_EXHAUSTION_MARKERS,
    is_billing_exhaustion_error,
    is_rate_limit_or_free_quota_text,
    is_single_model_client_incompatibility,
    is_single_model_rate_limit,
)
from adapters.quota_parts.policy import DEFAULT_RESILIENCE_CATALOG_PATH

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HTTP_TOO_MANY_REQUESTS = 429
_VARIANT_FAULT_CLASSES = frozenset(
    {
        "UPSTREAM_MODEL_DEPRECATED",
        "SKIPPED_BY_MODALITY",
        "UPSTREAM_ACCESS_GATE",
        "SKIPPED_VARIANT_QUARANTINED",
    }
)
_POOL_FAULT_CLASSES = frozenset({"SKIPPED_POOL_COOLING", "BILLING_REQUIRED"})
_TIMEOUT_FAULT_CLASSES = frozenset({"SKIPPED_SLOT_TIMEOUT_COOLING"})
_VARIANT_STATUS_CODES = frozenset({404, 410})
_POOL_STATUS_CODES = frozenset({402, 429})
_VARIANT_CLIENT_CODES = frozenset({400, 422})
_DEFAULT_ADMISSION_MAP: dict[str, Mapping[str, Any]] = {}
_FLOAT_KEYS: tuple[str, ...] = (
    "single_429_max_lockout_seconds",
    "multi_429_max_lockout_seconds",
    "daily_quota_reprobe_interval_seconds",
    "daily_header_min_seconds",
    "p95_timeout_headroom_multiplier",
    "min_adaptive_timeout_seconds",
    "max_adaptive_timeout_seconds",
    "max_timeout_backoff_seconds",
    "variant_quarantine_ttl_seconds",
    "maintain_recency_window_seconds",
)
_INT_KEYS: tuple[str, ...] = (
    "reprobe_max_in_flight",
    "rolling_window_size",
    "timeout_backoff_min_streak",
    "maintain_min_recent_failures",
)


def _load_default_admission_mapping() -> Mapping[str, Any]:
    if "raw" not in _DEFAULT_ADMISSION_MAP:
        doc = json.loads((_REPO_ROOT / DEFAULT_RESILIENCE_CATALOG_PATH).read_text(encoding="utf-8"))
        for entry in doc.get("resilience", ()):
            if (
                isinstance(entry, Mapping)
                and str(entry.get("status") or "") == "active"
                and isinstance((pol := entry.get("admission_policy")), Mapping)
            ):
                _DEFAULT_ADMISSION_MAP["raw"] = pol
                break
    if "raw" not in _DEFAULT_ADMISSION_MAP:
        raise ValueError("missing declarative admission_policy in catalogs/resilience.json")
    return _DEFAULT_ADMISSION_MAP["raw"]


def _db(key: str) -> Any:
    return field(default_factory=lambda: bool(_load_default_admission_mapping()[key]))


def _di(key: str) -> Any:
    return field(default_factory=lambda: int(_load_default_admission_mapping()[key]))


def _df(key: str) -> Any:
    return field(default_factory=lambda: float(_load_default_admission_mapping()[key]))


@dataclass(frozen=True)
class AdmissionPolicy:
    """Catalog-driven telemetry admission, re-probe decay, and rolling timeout bounds."""

    hard_cooldown_gate: bool = _db("hard_cooldown_gate")
    reprobe_max_in_flight: int = _di("reprobe_max_in_flight")
    single_429_max_lockout_seconds: float = _df("single_429_max_lockout_seconds")
    multi_429_max_lockout_seconds: float = _df("multi_429_max_lockout_seconds")
    daily_quota_reprobe_interval_seconds: float = _df("daily_quota_reprobe_interval_seconds")
    daily_header_min_seconds: float = _df("daily_header_min_seconds")
    stale_header_grace_seconds: float = _df("stale_header_grace_seconds")
    rolling_window_size: int = _di("rolling_window_size")
    timeout_rate_degrade_threshold: float = _df("timeout_rate_degrade_threshold")
    p95_timeout_headroom_multiplier: float = _df("p95_timeout_headroom_multiplier")
    min_adaptive_timeout_seconds: float = _df("min_adaptive_timeout_seconds")
    max_adaptive_timeout_seconds: float = _df("max_adaptive_timeout_seconds")
    max_timeout_backoff_seconds: float = _df("max_timeout_backoff_seconds")
    timeout_backoff_min_streak: int = _di("timeout_backoff_min_streak")
    variant_quarantine_ttl_seconds: float = _df("variant_quarantine_ttl_seconds")
    maintain_recency_window_seconds: float = _df("maintain_recency_window_seconds")
    maintain_min_recent_failures: int = _di("maintain_min_recent_failures")


class _AdmissionPolicyCache:
    policy: AdmissionPolicy | None = None
    ready: bool = False


def _num_ge(raw: Mapping[str, Any], key: str, default: float, *, low: float = 1.0) -> float:
    val = raw.get(key)
    if isinstance(val, int | float) and not isinstance(val, bool) and float(val) >= low:
        return float(val)
    return default


def _int_pos(raw: Mapping[str, Any], key: str, default: int) -> int:
    val = raw.get(key)
    return val if isinstance(val, int) and not isinstance(val, bool) and val >= 1 else default


def _unit_float(raw: Mapping[str, Any], key: str, default: float) -> float:
    val = raw.get(key)
    if isinstance(val, int | float) and not isinstance(val, bool) and 0.0 <= float(val) <= 1.0:
        return float(val)
    return default


def admission_policy_from_catalog(catalog: Mapping[str, Any] | None) -> AdmissionPolicy:
    """Parse ``admission_policy`` from a loaded ``catalogs/resilience.json`` mapping."""
    base = AdmissionPolicy()
    entries = catalog.get("resilience") if isinstance(catalog, Mapping) else None
    if not isinstance(entries, list):
        return base
    for entry in entries:
        if not isinstance(entry, Mapping) or str(entry.get("status") or "") != "active":
            continue
        raw = entry.get("admission_policy")
        if not isinstance(raw, Mapping):
            continue
        kwargs: dict[str, Any] = {
            "hard_cooldown_gate": bool(raw.get("hard_cooldown_gate", base.hard_cooldown_gate)),
            "timeout_rate_degrade_threshold": _unit_float(
                raw, "timeout_rate_degrade_threshold", base.timeout_rate_degrade_threshold
            ),
            "stale_header_grace_seconds": _num_ge(
                raw, "stale_header_grace_seconds", base.stale_header_grace_seconds, low=0.0
            ),
        }
        for key in _FLOAT_KEYS:
            kwargs[key] = _num_ge(raw, key, float(getattr(base, key)))
        for key in _INT_KEYS:
            kwargs[key] = _int_pos(raw, key, int(getattr(base, key)))
        return AdmissionPolicy(**kwargs)
    return base


def load_admission_policy(
    path: Path = DEFAULT_RESILIENCE_CATALOG_PATH, *, use_cache: bool = True
) -> AdmissionPolicy:
    """Load the active catalog ``AdmissionPolicy`` with in-process caching."""
    if use_cache and _AdmissionPolicyCache.ready and path == DEFAULT_RESILIENCE_CATALOG_PATH:
        return _AdmissionPolicyCache.policy or AdmissionPolicy()
    try:
        parsed: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        parsed = None
    policy = admission_policy_from_catalog(parsed if isinstance(parsed, Mapping) else None)
    if use_cache and path == DEFAULT_RESILIENCE_CATALOG_PATH:
        _AdmissionPolicyCache.policy, _AdmissionPolicyCache.ready = policy, True
    return policy


def clear_admission_policy_cache() -> None:
    """Clear the cached catalog ``AdmissionPolicy``."""
    _AdmissionPolicyCache.policy = None
    _AdmissionPolicyCache.ready = False


def _is_variant_fault(  # noqa: PLR0913
    *,
    fc: str,
    reason: str,
    detail: str,
    status_code: int | None,
    dead_model: bool,
    rate_limited: bool,
) -> bool:
    non_chat = False
    if detail:
        from adapters.model_check_parts.fault_classification import (  # noqa: PLC0415
            is_non_chat_endpoint_error,
        )

        non_chat = is_non_chat_endpoint_error(detail)
    single_429 = (
        rate_limited or status_code == _HTTP_TOO_MANY_REQUESTS
    ) and is_single_model_rate_limit(detail)
    single_400 = (
        status_code in _VARIANT_CLIENT_CODES or status_code is None
    ) and is_single_model_client_incompatibility(detail)
    v_client = status_code in _VARIANT_CLIENT_CODES and reason in {
        "http_400",
        "http_400_bad_request",
        "http_404",
        "http_404_not_found",
        "http_422",
    }
    v_reasons = {"skipped_by_modality", "access_gated", "skipped_variant_quarantined"}
    return bool(
        dead_model
        or fc in _VARIANT_FAULT_CLASSES
        or reason in v_reasons
        or status_code in _VARIANT_STATUS_CODES
        or non_chat
        or single_429
        or single_400
        or v_client
    )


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
    if (is_billing and is_variant) or _is_variant_fault(
        fc=fc,
        reason=reason,
        detail=detail,
        status_code=status_code,
        dead_model=dead_model,
        rate_limited=rate_limited,
    ):
        return "variant"
    pool_reasons = {
        "rate_limit_exceeded",
        "billing_required",
        "billing_tier_unavailable",
        "skipped_pool_cooling",
    }
    if (
        rate_limited
        or is_billing
        or fc in _POOL_FAULT_CLASSES
        or status_code in _POOL_STATUS_CODES
        or reason in pool_reasons
    ):
        return "pool"
    to_reasons = {"provider_timeout", "request_timeout", "skipped_slot_timeout_cooling"}
    return (
        "timeout" if (timed_out or fc in _TIMEOUT_FAULT_CLASSES or reason in to_reasons) else None
    )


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
        is_variant=bool(eff_up and base_up and eff_up != base_up),
    )
    return scope, (
        "BILLING_REQUIRED" if is_billing else str(fault_class or "UPSTREAM_MODEL_DEPRECATED")
    )


__all__ = [
    "BILLING_EXHAUSTION_MARKERS",
    "AdmissionPolicy",
    "admission_policy_from_catalog",
    "classify_fault_scope",
    "clear_admission_policy_cache",
    "is_billing_exhaustion_error",
    "is_rate_limit_or_free_quota_text",
    "is_single_model_client_incompatibility",
    "is_single_model_rate_limit",
    "load_admission_policy",
    "resolve_outcome_fault_scope",
]
