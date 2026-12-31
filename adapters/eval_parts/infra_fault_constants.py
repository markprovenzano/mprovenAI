"""Constant failure-reason and fault-class sets for eval infra-fault classification."""

from __future__ import annotations

import re
from collections.abc import Sequence

from adapters.model_check_parts.fault_attribution import FAULT_UPSTREAM_ACCESS_GATE
from adapters.model_check_parts.fault_classification import is_non_chat_endpoint_error
from adapters.quota_parts.admission_policy import is_billing_exhaustion_error

HTTP_STATUS_IN_TEXT_RE = re.compile(
    r"(?:\bhttp[\s/_-]+|\bstatus(?:[\s_]*code)?[\s:=]+)([45]\d{2})\b", re.IGNORECASE
)

BILLING_FAILURE_REASONS: frozenset[str] = frozenset(
    {"billing_required", "billing_tier_unavailable"}
)
TIMEOUT_FAILURE_REASONS: frozenset[str] = frozenset({"provider_timeout", "request_timeout"})
UNREACHABLE_FAILURE_REASONS: frozenset[str] = frozenset(
    {"endpoint_unreachable", "connection_refused"}
)
AUTH_FAILURE_REASONS: frozenset[str] = frozenset({"auth_error", "http_401", "http_403"})
NOT_FOUND_FAILURE_REASONS: frozenset[str] = frozenset(
    {"http_404_not_found", "http_404", "http_410"}
)
BAD_REQUEST_FAILURE_REASONS: frozenset[str] = frozenset(
    {"http_400_bad_request", "http_400", "http_422"}
)

TIMEOUT_ERROR_MARKERS: tuple[str, ...] = (
    "timed out",
    "timeout",
    "readtimeout",
    "connecttimeout",
    "socket timeout",
    "deadline exceeded",
    "provider_timeout",
    "request_timeout",
)
AUTH_ERROR_MARKERS: tuple[str, ...] = (
    "unauthorized",
    "invalid api key",
    "invalid_api_key",
    "authentication failed",
    "auth failed",
    "forbidden",
    "permission denied",
    "missing secret",
    "secret not found",
    "cloudflare 1010",
    "cloudflare error 1010",
    "error 1010",
)
BILLING_TIER_MARKERS: tuple[str, ...] = (
    "tier_unavailable",
    "billing_tier_unavailable",
    "billing tier",
    "payment required",
    "paid tier",
    "upgrade your plan",
    "credits required",
    "insufficient credits",
)
UPSTREAM_503_MARKERS: tuple[str, ...] = (
    "overloaded",
    "service unavailable",
    "temporarily unavailable",
    "bad gateway",
    "gateway timeout",
    "degraded function",
    "upstream outage",
    "upstream_503_overloaded",
)
BAD_REQUEST_MARKERS: tuple[str, ...] = (
    "bad request",
    "unprocessable entity",
    "malformed request",
    "invalid request",
    "http_400_bad_request",
)

NEUTRAL_REWARD_FAULT_CLASSES: frozenset[str] = frozenset(
    {
        "UPSTREAM_ACCESS_GATE",
        "SKIPPED_BY_MODALITY",
        "SKIPPED_POOL_COOLING",
        "SKIPPED_SLOT_TIMEOUT_COOLING",
        "SKIPPED_VARIANT_QUARANTINED",
    }
)
NEUTRAL_REWARD_FAILURE_REASONS: frozenset[str] = frozenset(
    {
        "access_gated",
        "skipped_by_modality",
        "skipped_pool_cooling",
        "skipped_slot_timeout_cooling",
        "skipped_variant_quarantined",
    }
)
TRANSIENT_UPSTREAM_5XX_REASONS: frozenset[str] = frozenset(
    {
        "http_500",
        "http_502",
        "http_503",
        "http_504",
        "service_unavailable",
        "upstream_503_overloaded",
    }
)
NEUTRAL_INFRA_REWARD_REASONS: frozenset[str] = (
    frozenset({"rate_limit_exceeded"})
    | TIMEOUT_FAILURE_REASONS
    | UNREACHABLE_FAILURE_REASONS
    | TRANSIENT_UPSTREAM_5XX_REASONS
)
INFRA_FAILURE_REASONS: frozenset[str] = (
    NEUTRAL_REWARD_FAILURE_REASONS
    | TRANSIENT_UPSTREAM_5XX_REASONS
    | BILLING_FAILURE_REASONS
    | TIMEOUT_FAILURE_REASONS
    | UNREACHABLE_FAILURE_REASONS
    | AUTH_FAILURE_REASONS
    | NOT_FOUND_FAILURE_REASONS
    | BAD_REQUEST_FAILURE_REASONS
    | frozenset(
        {
            "rate_limit_exceeded",
            "model_unavailable",
            "internal_param_error",
            "internal_routing_error",
            "internal_adapter_error",
        }
    )
)
INFRA_FAULT_CLASSES: frozenset[str] = NEUTRAL_REWARD_FAULT_CLASSES | frozenset(
    {
        "UPSTREAM_PROVIDER_FAULT",
        "UPSTREAM_MODEL_DEPRECATED",
        "SKIPPED_BUDGET_CAP",
        "INTERNAL_PARAM",
        "INTERNAL_ROUTING",
        "INTERNAL_ADAPTER",
    }
)
INFRA_BOOL_FLAGS: tuple[str, ...] = (
    "infra_fault",
    "rate_limited",
    "billing_required",
    "dead_model",
    "transient_error",
    "job_timed_out",
    "skipped_pool_cooling",
    "skipped_slot_timeout_cooling",
    "skipped_variant_quarantined",
)
BUDGET_EXEMPT_FAILURE_REASONS: frozenset[str] = (
    NEUTRAL_REWARD_FAILURE_REASONS
    | TRANSIENT_UPSTREAM_5XX_REASONS
    | BILLING_FAILURE_REASONS
    | TIMEOUT_FAILURE_REASONS
    | UNREACHABLE_FAILURE_REASONS
    | frozenset({"rate_limit_exceeded"})
)
BUDGET_EXEMPT_FAULT_CLASSES: frozenset[str] = NEUTRAL_REWARD_FAULT_CLASSES | frozenset(
    {"UPSTREAM_PROVIDER_FAULT"}
)

_EXPLICIT_PART_REASONS: frozenset[str] = frozenset(
    {
        "internal_param_error",
        "internal_routing_error",
        "internal_adapter_error",
        "access_gated",
        "skipped_by_modality",
    }
)
_UNREACHABLE_DETAIL_MARKERS: tuple[str, ...] = (
    "winerror 10061",
    "connection refused",
    "connectionrefusederror",
    "actively refused",
    "endpoint_unreachable",
    "connection_refused",
    "ollama unreachable",
    "unreachable",
    "failed to establish a new connection",
    "errno 111",
    "econnrefused",
)
_MISSING_DETAIL_MARKERS: tuple[str, ...] = (
    "not found",
    "does not exist",
    "model_not_found",
    "http_404_not_found",
    "deprecated",
    "decommissioned",
    "no longer available",
    "unknown model",
)
_TRANSPORT_FID_MAP: dict[str, str] = {
    "rate_limit_exceeded": "rate_limit_exceeded",
    "endpoint_unreachable": "connection_refused",
    "connection_refused": "connection_refused",
    "provider_timeout": "request_timeout",
    "request_timeout": "request_timeout",
    "upstream_503_overloaded": "upstream_503_overloaded",
    "http_404_not_found": "http_404_not_found",
    "http_400_bad_request": "http_400_bad_request",
    "auth_error": "auth_error",
}
_STATUS_CODE_REASON_MAP: dict[int, str] = {
    400: "http_400_bad_request",
    401: "auth_error",
    402: "billing_tier_unavailable",
    403: "auth_error",
    404: "http_404_not_found",
    408: "request_timeout",
    410: "http_404_not_found",
    422: "http_400_bad_request",
    429: "rate_limit_exceeded",
    502: "upstream_503_overloaded",
    503: "upstream_503_overloaded",
    504: "upstream_503_overloaded",
}


def status_code_failure_reason(code: int) -> str:
    """Map one HTTP status code into a concrete root-cause failure label."""
    return _STATUS_CODE_REASON_MAP.get(code, f"http_{code}")


def trajectory_fault_flags(
    fids: Sequence[str], reason: str | None
) -> tuple[bool, bool, bool, bool]:
    """Compute ``(rate_limited, billing_required, transient_error, dead_model)`` flags."""
    transient_ids = (
        TIMEOUT_FAILURE_REASONS | UNREACHABLE_FAILURE_REASONS | TRANSIENT_UPSTREAM_5XX_REASONS
    )
    rate_limited = "rate_limit_exceeded" in fids or reason == "rate_limit_exceeded"
    billing = (
        "billing_required" in fids
        or "billing_tier_unavailable" in fids
        or reason in BILLING_FAILURE_REASONS
    )
    transient = rate_limited or reason in transient_ids or any(f in transient_ids for f in fids)
    dead = (
        not transient
        and not rate_limited
        and not billing
        and (
            reason in NOT_FOUND_FAILURE_REASONS
            or (reason == "model_unavailable" and "model_unavailable" in fids)
        )
    )
    return rate_limited, billing, transient, dead


def _detail_root_cause(lowered: str) -> str | None:
    checks = (
        (_UNREACHABLE_DETAIL_MARKERS, "connection_refused"),
        (TIMEOUT_ERROR_MARKERS, "request_timeout"),
        (BILLING_TIER_MARKERS, "billing_tier_unavailable"),
        (UPSTREAM_503_MARKERS, "upstream_503_overloaded"),
        (_MISSING_DETAIL_MARKERS, "http_404_not_found"),
        (AUTH_ERROR_MARKERS, "auth_error"),
        (BAD_REQUEST_MARKERS, "http_400_bad_request"),
    )
    if is_billing_exhaustion_error(lowered):
        return "billing_tier_unavailable"
    return next((label for markers, label in checks if any(m in lowered for m in markers)), None)


def _classify_explicit_or_billing(raw_fid: str, fc: str, text: str, lowered: str) -> str | None:
    if fc == "SKIPPED_BY_MODALITY" or raw_fid == "skipped_by_modality":
        return "skipped_by_modality"
    if text and is_non_chat_endpoint_error(text):
        return "skipped_by_modality"
    if fc == FAULT_UPSTREAM_ACCESS_GATE or raw_fid == "access_gated":
        return "access_gated"
    if raw_fid in _EXPLICIT_PART_REASONS:
        return raw_fid
    if raw_fid in BILLING_FAILURE_REASONS or (
        text
        and (is_billing_exhaustion_error(text) or any(m in lowered for m in BILLING_TIER_MARKERS))
    ):
        return "billing_tier_unavailable"
    return None


def _resolved_http_status(status_code: int | None, text: str) -> int | None:
    if isinstance(status_code, int) and not isinstance(status_code, bool) and status_code > 0:
        return status_code
    match = HTTP_STATUS_IN_TEXT_RE.search(text) if text else None
    return int(match.group(1)) if match else None


def classify_concrete_failure_reason(
    *,
    status_code: int | None = None,
    failure_id: str | None = None,
    detail: str | None = None,
    fault_class: str | None = None,
) -> str | None:
    """Resolve concrete root-cause label, reserving ``model_unavailable`` for missing detail."""
    raw_fid = str(failure_id or "").strip()
    fc = str(fault_class or "").strip().upper()
    text = str(detail or "").strip()
    lowered = text.lower()
    if explicit := _classify_explicit_or_billing(raw_fid, fc, text, lowered):
        return explicit
    if mapped := _TRANSPORT_FID_MAP.get(raw_fid):
        return mapped
    if (code := _resolved_http_status(status_code, text)) is not None:
        return status_code_failure_reason(code)
    if text and (by_detail := _detail_root_cause(lowered)):
        return by_detail
    return raw_fid or None


__all__ = [
    "AUTH_ERROR_MARKERS",
    "AUTH_FAILURE_REASONS",
    "BAD_REQUEST_FAILURE_REASONS",
    "BAD_REQUEST_MARKERS",
    "BILLING_FAILURE_REASONS",
    "BILLING_TIER_MARKERS",
    "BUDGET_EXEMPT_FAILURE_REASONS",
    "BUDGET_EXEMPT_FAULT_CLASSES",
    "HTTP_STATUS_IN_TEXT_RE",
    "INFRA_BOOL_FLAGS",
    "INFRA_FAILURE_REASONS",
    "INFRA_FAULT_CLASSES",
    "NEUTRAL_INFRA_REWARD_REASONS",
    "NEUTRAL_REWARD_FAILURE_REASONS",
    "NEUTRAL_REWARD_FAULT_CLASSES",
    "NOT_FOUND_FAILURE_REASONS",
    "TIMEOUT_ERROR_MARKERS",
    "TIMEOUT_FAILURE_REASONS",
    "TRANSIENT_UPSTREAM_5XX_REASONS",
    "UNREACHABLE_FAILURE_REASONS",
    "UPSTREAM_503_MARKERS",
    "classify_concrete_failure_reason",
    "status_code_failure_reason",
    "trajectory_fault_flags",
]
