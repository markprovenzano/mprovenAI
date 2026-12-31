"""Infra fault classification, 429 metadata extraction, and non-blocking cooldown guards."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.model_check_parts.fault_classification import is_non_chat_endpoint_error
from adapters.quota import (
    DEFAULT_SWEEP_COOLDOWN_SKIP_SECONDS,
    peek_slot_cooldown_detail,
)

from .infra_fault_constants import (
    BILLING_FAILURE_REASONS,
    BUDGET_EXEMPT_FAILURE_REASONS,
    BUDGET_EXEMPT_FAULT_CLASSES,
    INFRA_BOOL_FLAGS,
    INFRA_FAILURE_REASONS,
    INFRA_FAULT_CLASSES,
    NEUTRAL_INFRA_REWARD_REASONS,
    NEUTRAL_REWARD_FAILURE_REASONS,
    NEUTRAL_REWARD_FAULT_CLASSES,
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
    if run.get("fault_owner") == "checker" or bool(run.get("checker_infra")):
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


def find_catalog_slot_entry(models_catalog: Any, slot_id: str) -> Mapping[str, Any] | None:
    """Locate one model catalog dictionary matching ``slot_id``."""
    raw = (
        models_catalog.get("models", [])
        if isinstance(models_catalog, Mapping)
        else (models_catalog if isinstance(models_catalog, Sequence) else ())
    )
    if isinstance(raw, str | bytes):
        return None
    for entry in raw:
        if isinstance(entry, Mapping) and str(entry.get("model_id") or "").strip() == slot_id:
            return entry
    return None


def _base_infra_metric(job: Mapping[str, Any]) -> dict[str, Any]:
    case = _as_mapping(job.get("case"))
    return {
        "pass_index": int(job.get("pass_index") or 1),
        "tested_role": str(job.get("tested_role") or "drafter"),
        "slot_id": str(job.get("display_slot_id") or job.get("slot_id") or ""),
        "base_slot_id": str(job.get("slot_id") or ""),
        "upstream_model": job.get("upstream_model_override"),
        "upstream_model_override": job.get("upstream_model_override"),
        "checker_slot_id": str(job.get("checker_slot_id") or ""),
        "case_id": str(case.get("case_id") or ""),
        "role_id": case.get("role_id"),
        "skill_id": case.get("skill_id"),
        "status": "blocked",
        "agreement_status": "blocked",
        "verdict_valid": False,
        "fault_owner": "drafter",
        "latency_ms": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "thinking_tokens": 0,
        "rate_limited": False,
        "billing_required": False,
        "dead_model": False,
        "transient_error": True,
        "checker_infra": False,
        "infra_fault": True,
        "fault_class": None,
        "fault_attribution": None,
        "last_http_status": None,
        "estimated_cost_usd": 0.0,
        "is_exploration_variant": bool(job.get("is_exploration_variant", False)),
    }


def build_timeout_metric(job: Mapping[str, Any], elapsed_ms: int) -> dict[str, Any]:
    """Build a structured single-job timeout metric isolating the slow call from sibling slots."""
    return {
        **_base_infra_metric(job),
        "latency_ms": max(1, int(elapsed_ms)),
        "job_timed_out": True,
        "failure_reason": "request_timeout",
        "last_error_reason": f"Per-job latency timeout exceeded ({elapsed_ms}ms).",
        "reward_signal": None,
    }


def build_skipped_cooling_metric(
    job: Mapping[str, Any],
    remaining_seconds: float,
    cooling_key: str,
    *,
    cooldown_scope: str = "pool",
) -> dict[str, Any]:
    """Build a pool or slot-timeout cooldown skip metric without issuing an HTTP call."""
    rounded, is_slot = (
        round(max(0.0, float(remaining_seconds)), 3),
        cooldown_scope == "slot_timeout",
    )
    msg = (
        f"Skipped outbound call while slot timeout cooldown clears ({rounded:.1f}s remaining)."
        if is_slot
        else f"Skipped outbound call while pool/bucket cools ({rounded:.1f}s remaining)."
    )
    return {
        **_base_infra_metric(job),
        "skipped_pool_cooling": not is_slot,
        "skipped_slot_timeout_cooling": is_slot,
        "cooldown_remaining_seconds": rounded,
        "cooling_slot_key" if is_slot else "cooling_pool_key": cooling_key,
        "failure_reason": "skipped_slot_timeout_cooling" if is_slot else "skipped_pool_cooling",
        "fault_class": "SKIPPED_SLOT_TIMEOUT_COOLING" if is_slot else "SKIPPED_POOL_COOLING",
        "last_error_reason": msg,
        "reward_signal": None,
    }


def check_job_pool_cooldown(
    active: Mapping[str, Any],
    slot_id: str,
    d_ovr: Mapping[str, Any] | None,
    ctx: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Return a pool or slot-timeout cooldown skip metric when an active cooldown is open."""
    if "cooldown_skip_threshold_seconds" in ctx:
        raw_t = ctx.get("cooldown_skip_threshold_seconds")
        if (
            raw_t is None
            or isinstance(raw_t, bool)
            or not isinstance(raw_t, int | float)
            or float(raw_t) < 0
        ):
            return None
        threshold = float(raw_t)
    else:
        threshold = 0.0 if DEFAULT_SWEEP_COOLDOWN_SKIP_SECONDS >= 0 else 0.0
    if slot_id in (ctx.get("local_slot_set") or set()):
        return None
    slot_entry = find_catalog_slot_entry(ctx.get("models_catalog"), slot_id)
    if slot_entry is None:
        return None
    sec_ovr = (
        str(d_ovr.get("secret_ref") or "").strip() or None if isinstance(d_ovr, Mapping) else None
    )
    ep_ovr = (
        str(d_ovr.get("endpoint_url") or "").strip() or None if isinstance(d_ovr, Mapping) else None
    )
    up_ovr = (
        str(active.get("upstream_model_override") or "").strip()
        or (str(d_ovr.get("upstream_model") or "").strip() if isinstance(d_ovr, Mapping) else "")
        or None
    )
    rem, ckey, scope = peek_slot_cooldown_detail(
        slot_entry,
        governor=ctx.get("quota_governor"),
        secret_ref_override=sec_ovr,
        endpoint_url_override=ep_ovr,
        upstream_model_override=up_ovr,
    )
    if rem > threshold:
        return build_skipped_cooling_metric(active, rem, ckey, cooldown_scope=scope or "pool")
    return None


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
    "build_skipped_cooling_metric",
    "build_timeout_metric",
    "check_job_pool_cooldown",
    "extract_rate_limit_metadata",
    "find_catalog_slot_entry",
    "format_rate_limit_reason",
    "is_budget_exempt_infra_fault",
    "is_drafter_infra_fault",
    "is_infra_fault_metric",
    "is_neutral_exclusion_metric",
    "is_neutral_reward_metric",
]
