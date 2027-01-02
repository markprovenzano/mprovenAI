"""Infra fault classification, 429 metadata extraction, and non-blocking cooldown guards."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.model_check_parts.fault_attribution import FAULT_UPSTREAM_ACCESS_GATE
from adapters.model_check_parts.fault_classification import is_non_chat_endpoint_error
from adapters.quota_engine.classifier_rules import HTTP_PAYMENT_REQUIRED, strip_urls

from .faults.metric_builders import (
    build_checker_unavailable_metric,
    build_skipped_cooling_metric,
    build_timeout_metric,
    check_job_pool_cooldown,
    find_catalog_slot_entry,
)
from .infra_fault_constants import (
    _EXPLICIT_PART_REASONS,
    _HTTP_TOO_MANY_REQUESTS,
    _TRANSPORT_FID_MAP,
    BILLING_FAILURE_REASONS,
    BUDGET_EXEMPT_FAILURE_REASONS,
    BUDGET_EXEMPT_FAULT_CLASSES,
    HTTP_STATUS_IN_TEXT_RE,
    INFRA_BOOL_FLAGS,
    INFRA_FAILURE_REASONS,
    INFRA_FAULT_CLASSES,
    NEUTRAL_INFRA_REWARD_REASONS,
    NEUTRAL_REWARD_FAILURE_REASONS,
    NEUTRAL_REWARD_FAULT_CLASSES,
    detail_root_cause,
    has_billing_tier_prose,
    status_code_failure_reason,
    trajectory_fault_flags,
)
from .runtime_policy import append_sweep_halt_trace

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
    "BUDGET_EXEMPT_FAILURE_REASONS",
    "BUDGET_EXEMPT_FAULT_CLASSES",
    "INFRA_FAILURE_REASONS",
    "INFRA_FAULT_CLASSES",
    "NEUTRAL_INFRA_REWARD_REASONS",
    "NEUTRAL_REWARD_FAILURE_REASONS",
    "NEUTRAL_REWARD_FAULT_CLASSES",
    "append_sweep_halt_trace",
    "build_checker_unavailable_metric",
    "build_skipped_cooling_metric",
    "build_timeout_metric",
    "check_job_pool_cooldown",
    "classify_concrete_failure_reason",
    "extract_rate_limit_metadata",
    "find_catalog_slot_entry",
    "format_rate_limit_reason",
    "is_budget_exempt_infra_fault",
    "is_drafter_infra_fault",
    "is_infra_fault_metric",
    "is_neutral_exclusion_metric",
    "is_neutral_reward_metric",
    "trajectory_fault_flags",
]
