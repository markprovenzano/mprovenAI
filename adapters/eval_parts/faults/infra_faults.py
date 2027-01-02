"""Infrastructure fault constants, neutral-reward classification, and metric builders."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from adapters.eval_parts.execution.runtime_policy import append_sweep_halt_trace
from adapters.eval_parts.faults.metric_builders import (
    build_checker_unavailable_metric,
    build_skipped_cooling_metric,
    build_timeout_metric,
    check_job_pool_cooldown,
    find_catalog_slot_entry,
)
from adapters.model_check_parts.fault_attribution import (
    FAULT_UPSTREAM_ACCESS_GATE,
    is_non_chat_endpoint_error,
)
from adapters.quota_engine.classifier_rules import HTTP_PAYMENT_REQUIRED, strip_urls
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


_INFRA_BOOL_FLAGS = INFRA_BOOL_FLAGS

_HTTP_CLIENT_ERROR_MIN = 400

_HTTP_SERVER_ERROR_MIN = 500

_HTTP_SERVER_ERROR_MAX = 599

_HTTP_REASON_LEN = 8


def is_neutral_exclusion_metric(run: Mapping[str, Any]) -> bool:
    """Return True for access-gate, non-chat modality, variant, or cooling skips."""
    if (
        bool(run.get("skipped_pool_cooling"))
        or bool(run.get("skipped_slot_timeout_cooling"))
        or bool(run.get("skipped_variant_quarantined"))
    ):
        return True
    fc = str(run.get("fault_class") or "").strip().upper()
    if fc in NEUTRAL_REWARD_FAULT_CLASSES:
        return True
    reason = str(run.get("failure_reason") or "").strip().lower()
    if reason in NEUTRAL_REWARD_FAILURE_REASONS:
        return True
    err_detail = str(run.get("last_error_reason") or "").strip()
    return bool(err_detail and is_non_chat_endpoint_error(err_detail))


def _is_transient_http_5xx(run: Mapping[str, Any], reason: str) -> bool:
    if reason.startswith("http_5") and len(reason) == _HTTP_REASON_LEN and reason[5:].isdigit():
        return True
    code = run.get("last_http_status")
    return (
        isinstance(code, int)
        and not isinstance(code, bool)
        and _HTTP_SERVER_ERROR_MIN <= code <= _HTTP_SERVER_ERROR_MAX
        and is_infra_fault_metric(run)
    )


def is_neutral_reward_metric(run: Mapping[str, Any]) -> bool:
    """Return True when ``run`` keeps a neutral ``None`` reward (skips and infra faults)."""
    if (
        is_neutral_exclusion_metric(run)
        or bool(run.get("rate_limited"))
        or bool(run.get("job_timed_out"))
    ):
        return True
    reason = str(run.get("failure_reason") or "").strip().lower()
    is_variant_billing = (
        bool(run.get("billing_required")) or reason in BILLING_FAILURE_REASONS
    ) and (
        bool(run.get("is_exploration_variant"))
        or bool(str(run.get("upstream_model_override") or "").strip())
    )
    return (
        is_variant_billing
        or reason in NEUTRAL_INFRA_REWARD_REASONS
        or _is_transient_http_5xx(run, reason)
    )


def is_infra_fault_metric(run: Mapping[str, Any]) -> bool:
    """Return True when ``run`` reflects an infra, transport, quota, or access-gate fault."""
    if (
        run.get("fault_owner") == "checker"
        or run.get("fault_role") == "checker"
        or bool(run.get("checker_infra"))
    ):
        return False
    if is_neutral_exclusion_metric(run) or any(bool(run.get(flag)) for flag in _INFRA_BOOL_FLAGS):
        return True
    fc = str(run.get("fault_class") or "").strip().upper()
    if fc in INFRA_FAULT_CLASSES:
        return True
    reason = str(run.get("failure_reason") or "").strip()
    if reason in INFRA_FAILURE_REASONS or reason.startswith("http_"):
        return True
    code = run.get("last_http_status")
    return isinstance(code, int) and not isinstance(code, bool) and code >= _HTTP_CLIENT_ERROR_MIN


def is_budget_exempt_infra_fault(metric: Mapping[str, Any]) -> bool:
    """Return True for infra/rate-limit/cooldown faults exempt from consecutive failure halts."""
    if is_infra_fault_metric(metric):
        return True
    if str(metric.get("failure_reason") or "").strip() in BUDGET_EXEMPT_FAILURE_REASONS:
        return True
    return str(metric.get("fault_class") or "").strip().upper() in BUDGET_EXEMPT_FAULT_CLASSES


def _optional_nonneg_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _hot_quota_source(gov: Any) -> str | None:
    if not isinstance(gov, Mapping):
        return None
    for key in ("buckets", "pools"):
        rows = gov.get(key)
        if not isinstance(rows, Sequence) or isinstance(rows, str | bytes):
            continue
        for item in rows:
            if not isinstance(item, Mapping):
                continue
            cool = item.get("cooldown_seconds")
            if (
                isinstance(cool, int | float)
                and not isinstance(cool, bool)
                and float(cool) > 0
                and (src := str(item.get("quota_source") or "").strip())
            ):
                return src
    return None


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def extract_rate_limit_metadata(part: Any) -> tuple[int | None, str | None]:
    """Extract ``(retry_after_seconds, quota_source)`` from a role error or quota payload."""
    if not isinstance(part, Mapping):
        return None, None
    err, obs = _as_mapping(part.get("error")), _as_mapping(part.get("quota_observation"))
    retry_after = _optional_nonneg_int(err.get("retry_after_seconds"))
    if retry_after is None:
        retry_after = _optional_nonneg_int(obs.get("retry_after_seconds"))
    qsrc = str(err.get("quota_source") or obs.get("quota_source") or "").strip() or None
    return retry_after, qsrc or _hot_quota_source(part.get("quota_governor"))


def _classify_billing_reason(raw_fid: str, text: str, prose: str, code: int | None) -> str | None:
    if code == HTTP_PAYMENT_REQUIRED:
        return "billing_tier_unavailable"
    billing_prose = has_billing_tier_prose(text, prose, status_code=code)
    if raw_fid in BILLING_FAILURE_REASONS:
        return (
            "rate_limit_exceeded"
            if code == _HTTP_TOO_MANY_REQUESTS and text and not billing_prose
            else "billing_tier_unavailable"
        )
    return "billing_tier_unavailable" if billing_prose else None


def _classify_explicit_or_billing(
    raw_fid: str, fc: str, text: str, prose: str, *, code: int | None = None
) -> str | None:
    if "SKIPPED_BY_MODALITY" in (fc, raw_fid.upper()) or (
        text and is_non_chat_endpoint_error(text)
    ):
        return "skipped_by_modality"
    if fc == FAULT_UPSTREAM_ACCESS_GATE or raw_fid == "access_gated":
        return "access_gated"
    return (
        raw_fid
        if raw_fid in _EXPLICIT_PART_REASONS
        else _classify_billing_reason(raw_fid, text, prose, code)
    )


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
    raw_fid, fc = str(failure_id or "").strip(), str(fault_class or "").strip().upper()
    text = str(detail or "").strip()
    prose, code = strip_urls(text).lower(), _resolved_http_status(status_code, text)
    if explicit := _classify_explicit_or_billing(raw_fid, fc, text, prose, code=code):
        return explicit
    if mapped := _TRANSPORT_FID_MAP.get(raw_fid):
        return mapped
    if code is not None:
        return status_code_failure_reason(code)
    if prose and (by_detail := detail_root_cause(prose, status_code=code)):
        return by_detail
    return raw_fid or None


def is_drafter_infra_fault(metric: Mapping[str, Any], report: Mapping[str, Any]) -> bool:
    """Return True when the drafter failed due to transport, quota, or infra fault."""
    if is_infra_fault_metric(metric):
        return True
    drafter = report.get("drafter")
    return (
        isinstance(drafter, Mapping)
        and drafter.get("status") == "error"
        and not bool(metric.get("checker_infra"))
    )


def format_rate_limit_reason(
    redacted_detail: str, retry_after: int | None, quota_source: str | None
) -> str:
    """Format an HTTP 429 diagnostic string with redacted detail, retry-after, and quota source."""
    parts = [
        *(
            [f"retry_after={retry_after}s"]
            if retry_after is not None and "retry_after=" not in redacted_detail
            else []
        ),
        *(
            [f"quota_source={quota_source}"]
            if quota_source and "quota_source=" not in redacted_detail
            else []
        ),
    ]
    meta = ", ".join(parts)
    if redacted_detail:
        return f"HTTP 429: {redacted_detail} ({meta})" if meta else f"HTTP 429: {redacted_detail}"
    return f"HTTP 429 (rate_limit_exceeded; {meta})" if meta else "HTTP 429 (rate_limit_exceeded)"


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
    "append_sweep_halt_trace",
    "build_checker_unavailable_metric",
    "build_skipped_cooling_metric",
    "build_timeout_metric",
    "check_job_pool_cooldown",
    "classify_concrete_failure_reason",
    "detail_root_cause",
    "extract_rate_limit_metadata",
    "find_catalog_slot_entry",
    "format_rate_limit_reason",
    "has_billing_tier_prose",
    "is_budget_exempt_infra_fault",
    "is_drafter_infra_fault",
    "is_infra_fault_metric",
    "is_neutral_exclusion_metric",
    "is_neutral_reward_metric",
    "status_code_failure_reason",
    "trajectory_fault_flags",
]
