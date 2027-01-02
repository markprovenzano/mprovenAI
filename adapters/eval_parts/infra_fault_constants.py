"""Constant failure-reason and fault-class sets for eval infra-fault classification."""

from __future__ import annotations

import re
from collections.abc import Sequence

from adapters.quota_parts.admission_policy import (
    is_billing_exhaustion_error,
    is_rate_limit_or_free_quota_text,
)

_HTTP_TOO_MANY_REQUESTS = 429

HTTP_STATUS_IN_TEXT_RE = re.compile(
    r"(?:\bhttp[\s/_-]+|\bstatus(?:[\s_]*code)?[\s:=]+)([45]\d{2})\b", re.IGNORECASE
)

BILLING_FAILURE_REASONS = frozenset({"billing_required", "billing_tier_unavailable"})
TIMEOUT_FAILURE_REASONS = frozenset({"provider_timeout", "request_timeout"})
UNREACHABLE_FAILURE_REASONS = frozenset({"endpoint_unreachable", "connection_refused"})
AUTH_FAILURE_REASONS = frozenset({"auth_error", "secret_unavailable", "http_401", "http_403"})
NOT_FOUND_FAILURE_REASONS = frozenset({"http_404_not_found", "http_404", "http_410"})
BAD_REQUEST_FAILURE_REASONS = frozenset({"http_400_bad_request", "http_400", "http_422"})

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
_SECRET_UNAVAILABLE_MARKERS: tuple[str, ...] = (
    "secret_unavailable",
    "endpoint_secret_vars",
    "secret_resolver required",
    "vault is locked",
    "bitwarden vault is locked",
    "missing secret",
    "secret not found",
)
_HARD_BILLING_TIER_MARKERS: tuple[str, ...] = (
    "tier_unavailable",
    "billing_tier_unavailable",
    "billing tier",
    "payment required",
    "credits required",
    "insufficient credits",
)
_SOFT_UPSELL_BILLING_MARKERS: tuple[str, ...] = ("paid tier", "upgrade your plan")
BILLING_TIER_MARKERS: tuple[str, ...] = (*_HARD_BILLING_TIER_MARKERS, *_SOFT_UPSELL_BILLING_MARKERS)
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
        "checker_unavailable",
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
BUDGET_EXEMPT_FAILURE_REASONS = (
    NEUTRAL_REWARD_FAILURE_REASONS | NEUTRAL_INFRA_REWARD_REASONS | BILLING_FAILURE_REASONS
)
BUDGET_EXEMPT_FAULT_CLASSES = NEUTRAL_REWARD_FAULT_CLASSES | frozenset({"UPSTREAM_PROVIDER_FAULT"})
CHECKER_INFRA_IDS = (
    frozenset(
        {
            "model_unavailable",
            "rate_limit_exceeded",
            "secret_unavailable",
            "checker_unavailable",
            "distinct_model_family_violation",
        }
    )
    | UNREACHABLE_FAILURE_REASONS
    | TIMEOUT_FAILURE_REASONS
    | TRANSIENT_UPSTREAM_5XX_REASONS
    | AUTH_FAILURE_REASONS
    | BILLING_FAILURE_REASONS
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
_UNREACHABLE_DETAIL_RE = re.compile(
    r"winerror 10061|connection refused|connectionrefusederror|actively refused|"
    r"endpoint_unreachable|connection_refused|ollama unreachable|unreachable|"
    r"failed to establish a new connection|errno 111|econnrefused"
)
_MISSING_DETAIL_RE = re.compile(
    r"not found|does not exist|model_not_found|http_404_not_found|"
    r"deprecated|decommissioned|no longer available|unknown model"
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
    "secret_unavailable": "secret_unavailable",
    "checker_unavailable": "checker_unavailable",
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


def has_billing_tier_prose(text: str, prose: str, *, status_code: int | None = None) -> bool:
    """Return True when prose indicates confirmed billing/tier unavailability."""
    if not text:
        return False
    if is_billing_exhaustion_error(text, status_code=status_code) or any(
        m in prose for m in _HARD_BILLING_TIER_MARKERS
    ):
        return True
    if any(m in prose for m in _SOFT_UPSELL_BILLING_MARKERS):
        return not (
            status_code == _HTTP_TOO_MANY_REQUESTS and is_rate_limit_or_free_quota_text(prose)
        )
    return False


def detail_root_cause(prose: str, *, status_code: int | None = None) -> str | None:
    """Infer concrete failure label from lowercased error prose."""
    if any(m in prose for m in _SECRET_UNAVAILABLE_MARKERS):
        return "secret_unavailable"
    if has_billing_tier_prose(prose, prose, status_code=status_code):
        return "billing_tier_unavailable"
    checks: tuple[tuple[re.Pattern[str] | tuple[str, ...], str], ...] = (
        (_UNREACHABLE_DETAIL_RE, "connection_refused"),
        (TIMEOUT_ERROR_MARKERS, "request_timeout"),
        (UPSTREAM_503_MARKERS, "upstream_503_overloaded"),
        (_MISSING_DETAIL_RE, "http_404_not_found"),
        (AUTH_ERROR_MARKERS, "auth_error"),
        (BAD_REQUEST_MARKERS, "http_400_bad_request"),
    )
    for matcher, label in checks:
        hit = (
            matcher.search(prose)
            if isinstance(matcher, re.Pattern)
            else any(m in prose for m in matcher)
        )
        if hit:
            return label
    return None


__all__ = [
    "AUTH_ERROR_MARKERS",
    "AUTH_FAILURE_REASONS",
    "BAD_REQUEST_FAILURE_REASONS",
    "BAD_REQUEST_MARKERS",
    "BILLING_FAILURE_REASONS",
    "BILLING_TIER_MARKERS",
    "BUDGET_EXEMPT_FAILURE_REASONS",
    "BUDGET_EXEMPT_FAULT_CLASSES",
    "CHECKER_INFRA_IDS",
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
    "_EXPLICIT_PART_REASONS",
    "_HTTP_TOO_MANY_REQUESTS",
    "_TRANSPORT_FID_MAP",
    "detail_root_cause",
    "has_billing_tier_prose",
    "status_code_failure_reason",
    "trajectory_fault_flags",
]
