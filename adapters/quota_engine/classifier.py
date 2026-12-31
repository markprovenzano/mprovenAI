"""4-way HTTP 429 / 402 quota fault classifier with learned-limit and calendar reset support."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from adapters.quota_engine.catalog import EffectiveModelQuota, QuotaWindowSpec, ScarcityPolicy
from adapters.quota_engine.classifier_rules import (
    BILLING_PROSE_RE,
    HTTP_PAYMENT_REQUIRED,
    LONG_WINDOW_RE,
    MAX_BURST_COOLDOWN_SECONDS,
    MIN_BURST_COOLDOWN_SECONDS,
    OUTPUT_TOKEN_LIMIT_RE,
    PAYLOAD_LIMIT_RE,
    SHORT_HEADER_CEILING_SECONDS,
    SHORT_WINDOW_RE,
    TIER_UNAVAILABLE_RE,
    extract_body_limit,
    extract_header_reset,
    header_remaining_requests,
    is_rpd_window,
    is_token_window_name,
    lower_headers,
    payload_target_reset,
    strip_urls,
    update_row_from_header_fields,
)
from adapters.quota_engine.clock_resets import (
    next_window_reset_utc,
    parse_provider_reset_header,
    to_iso_utc,
    utc_now,
)
from adapters.quota_engine.sqlite_store import RuntimeStateStore, blank_window_row
from mprovenAI.harness.runtime_policy import redact_sensitive_text

_extract_header_reset = extract_header_reset


@dataclass(frozen=True)
class QuotaFaultClassification:
    """Structured outcome of classifying one HTTP 429 or 402 provider response."""

    category: str
    window_name: str
    scope_type: str
    blocked_until_utc: datetime | None
    retry_after_seconds: int
    learned_limit: int | None
    tier_unavailable: bool
    reason: str


def _find_window(
    quota: EffectiveModelQuota, *, long_window: bool, prefer_tokens: bool = False
) -> tuple[str, QuotaWindowSpec | None]:
    long_policies = {"calendar_midnight_tz", "calendar_month_utc"}
    candidates: list[tuple[str, QuotaWindowSpec]] = [("model", w) for w in quota.model_windows] + [
        ("account", w) for w in quota.account_windows
    ]
    matched = [p for p in candidates if (p[1].reset_policy in long_policies) == long_window]
    if prefer_tokens:
        for pair in matched:
            if pair[1].metric == "tokens":
                return pair
    return matched[0] if matched else (candidates[0] if candidates else ("model", None))


def _is_tier_unavailable(status_code: int | None, prose_lowered: str) -> bool:
    return status_code == HTTP_PAYMENT_REQUIRED or bool(TIER_UNAVAILABLE_RE.search(prose_lowered))


def _tier_unavailable_fault(quota: EffectiveModelQuota, redacted: str) -> QuotaFaultClassification:
    scope = "account" if quota.limit_scope == "account_wide" else "model"
    return QuotaFaultClassification(
        "tier_unavailable",
        "tier_access",
        scope,
        None,
        0,
        0,
        True,
        redacted or "tier_unavailable",
    )


def _extract_reset_signals(
    headers: Mapping[str, str] | None, current: datetime
) -> tuple[int | None, datetime | None, datetime | None, float | None]:
    lower_hdrs = lower_headers(headers)
    rem_req = header_remaining_requests(lower_hdrs)
    ra_raw = lower_hdrs.get("retry-after")
    retry_after_dt = parse_provider_reset_header(ra_raw, now=current) if ra_raw else None
    header_reset = extract_header_reset(lower_hdrs, current)
    header_wait_s = max(0.0, (header_reset - current).total_seconds()) if header_reset else None
    return rem_req, retry_after_dt, header_reset, header_wait_s


def _classify_transient_burst(
    quota: EffectiveModelQuota,
    scarcity_policy: ScarcityPolicy | None,
    current: datetime,
    redacted: str,
) -> QuotaFaultClassification:
    base_burst = int((scarcity_policy or ScarcityPolicy()).default_upstream_burst_cooldown_seconds)
    clamped = max(MIN_BURST_COOLDOWN_SECONDS, min(MAX_BURST_COOLDOWN_SECONDS, base_burst))
    scope, spec = _find_window(quota, long_window=False)
    return QuotaFaultClassification(
        "upstream_transient_burst",
        spec.window_name if spec else "burst",
        scope,
        current + timedelta(seconds=clamped),
        clamped,
        None,
        False,
        redacted or "upstream_transient_burst",
    )


def _is_long_window_signal(lowered_body: str, header_wait_s: float | None) -> bool:
    return bool(LONG_WINDOW_RE.search(lowered_body)) or (
        header_wait_s is not None and header_wait_s >= SHORT_HEADER_CEILING_SECONDS
    )


def _is_short_window_signal(lowered_body: str, header_wait_s: float | None) -> bool:
    return bool(SHORT_WINDOW_RE.search(lowered_body)) or (
        header_wait_s is not None and 0 <= header_wait_s < SHORT_HEADER_CEILING_SECONDS
    )


def _classify_long_window(
    quota: EffectiveModelQuota,
    header_reset: datetime | None,
    current: datetime,
    redacted: str,
    *,
    remaining_requests: int | None = None,
) -> QuotaFaultClassification:
    scope, spec = _find_window(quota, long_window=True)
    wname, reason = (spec.window_name if spec else "rpd"), (redacted or "long_window_exhausted")
    if remaining_requests is not None and remaining_requests > 0 and is_rpd_window(wname):
        return QuotaFaultClassification(
            "long_window_exhausted", wname, scope, None, 0, None, False, reason
        )
    tz_name = (spec.timezone if spec and spec.timezone else None) or quota.reset_timezone
    cal_reset = next_window_reset_utc(
        spec.reset_policy if spec else "calendar_midnight_tz",
        now=current,
        window_seconds=spec.window_seconds if spec else None,
        tz_name=tz_name,
    )
    target = (
        header_reset
        if (header_reset and (not cal_reset or header_reset > cal_reset))
        else cal_reset
    ) or (current + timedelta(hours=1))
    wait_s = max(1, int((target - current).total_seconds()))
    return QuotaFaultClassification(
        "long_window_exhausted", wname, scope, target, wait_s, None, False, reason
    )


def _classify_short_window(  # noqa: PLR0913
    quota: EffectiveModelQuota,
    *,
    lowered: str,
    header_reset: datetime | None,
    retry_after_dt: datetime | None,
    used_by_window: Mapping[str, int] | None,
    current: datetime,
    redacted: str,
    is_payload_limit: bool = False,
) -> QuotaFaultClassification:
    prefer_tokens = is_payload_limit or any(k in lowered for k in ("token", "tpm", "otpm"))
    scope, spec = _find_window(quota, long_window=False, prefer_tokens=prefer_tokens)
    wname = spec.window_name if spec else ("tpm" if prefer_tokens else "rpm")
    default_s = spec.window_seconds if spec and spec.window_seconds else 60
    target = (
        payload_target_reset(retry_after_dt, header_reset, spec, current)
        if is_payload_limit
        else (header_reset or (current + timedelta(seconds=default_s)))
    )
    wait_s = max(1, int((target - current).total_seconds()))
    learned = extract_body_limit(lowered) if is_payload_limit else None
    if learned is None and isinstance(used_by_window, Mapping):
        used = int(used_by_window.get(wname) or 0)
        if used > 0 and (spec is None or spec.limit is None or used < spec.limit):
            learned = used
    reason = redacted or "short_window_exhausted"
    if (
        is_payload_limit
        and OUTPUT_TOKEN_LIMIT_RE.search(lowered)
        and not OUTPUT_TOKEN_LIMIT_RE.search(reason)
    ):
        reason = f"OTPM: {reason}"[:200]
    return QuotaFaultClassification(
        "short_window_exhausted",
        wname,
        scope,
        target,
        wait_s,
        learned,
        False,
        reason,
    )


def classify_quota_fault(  # noqa: PLR0913
    *,
    status_code: int | None,
    error_body: str | None,
    headers: Mapping[str, str] | None,
    effective_quota: EffectiveModelQuota,
    used_by_window: Mapping[str, int] | None = None,
    scarcity_policy: ScarcityPolicy | None = None,
    now: datetime | float | int | None = None,
) -> QuotaFaultClassification:
    """Classify an HTTP 429/402 failure into one of four deterministic quota fault buckets."""
    current = utc_now(now)
    full_redacted = redact_sensitive_text(str(error_body or "").strip(), redact_pii=True)
    redacted, lowered = full_redacted[:200], full_redacted.lower()
    prose_lowered = strip_urls(lowered)
    if _is_tier_unavailable(status_code, prose_lowered):
        return _tier_unavailable_fault(effective_quota, redacted)
    rem_req, retry_after_dt, header_reset, header_wait_s = _extract_reset_signals(headers, current)

    def _short(payload: bool = False) -> QuotaFaultClassification:
        return _classify_short_window(
            effective_quota,
            lowered=lowered,
            header_reset=header_reset,
            retry_after_dt=retry_after_dt,
            used_by_window=used_by_window,
            current=current,
            redacted=redacted,
            is_payload_limit=payload,
        )

    if PAYLOAD_LIMIT_RE.search(lowered):
        return _short(payload=True)
    if SHORT_WINDOW_RE.search(lowered) and not LONG_WINDOW_RE.search(lowered):
        return _short()
    if _is_long_window_signal(lowered, header_wait_s):
        return _classify_long_window(
            effective_quota, header_reset, current, redacted, remaining_requests=rem_req
        )
    if _is_short_window_signal(lowered, header_wait_s):
        return _short()
    return (
        _tier_unavailable_fault(effective_quota, redacted)
        if BILLING_PROSE_RE.search(prose_lowered)
        else _classify_transient_burst(effective_quota, scarcity_policy, current, redacted)
    )


def _skey(quota: EffectiveModelQuota, scope_type: str) -> str:
    return quota.provider_id if scope_type == "account" else quota.upstream_model


def apply_mapped_headers(
    store: RuntimeStateStore,
    quota: EffectiveModelQuota,
    headers: Mapping[str, str] | None,
    rows: dict[tuple[str, str], dict[str, Any]],
    current: datetime,
) -> None:
    """Apply provider ``header_mapping`` fields into SQLite with ``source='live_header'``."""
    if not isinstance(headers, Mapping) or not quota.header_mapping:
        return
    lower = lower_headers(headers)
    grouped: dict[tuple[str, str], dict[str, str]] = {}
    for hname, mspec in quota.header_mapping.items():
        if val := lower.get(hname):
            grouped.setdefault((mspec.scope, mspec.window_name), {})[mspec.field] = val
    now_iso = to_iso_utc(current) or ""
    for (st, wname), fields in grouped.items():
        metric = "tokens" if is_token_window_name(wname) else "requests"
        row = rows.get((st, wname)) or blank_window_row(
            quota.provider_id,
            st,
            _skey(quota, st),
            wname,
            metric=metric,
            now_iso=now_iso,
            source="live_header",
        )
        rows[(st, wname)] = row
        kept_learned = update_row_from_header_fields(row, fields, current)
        row["source"] = "learned_429" if kept_learned else "live_header"
        row["updated_at_utc"] = now_iso
        store.upsert_window(row)


def persist_classified_fault(  # noqa: PLR0913
    store: RuntimeStateStore,
    quota: EffectiveModelQuota,
    rows: Mapping[tuple[str, str], dict[str, Any]],
    *,
    status_code: int,
    error_body: str | None,
    headers: Mapping[str, str] | None,
    scarcity_policy: ScarcityPolicy,
    current: datetime,
) -> dict[str, Any]:
    """Classify an HTTP 429/402 failure and persist its cooldown/limit/tier state."""
    now_iso = to_iso_utc(current) or ""
    used_map = {wn: int(r.get("used_value") or 0) for (_s, wn), r in rows.items()}
    fault = classify_quota_fault(
        status_code=status_code,
        error_body=error_body,
        headers=headers,
        effective_quota=quota,
        used_by_window=used_map,
        scarcity_policy=scarcity_policy,
        now=current,
    )
    row = dict(
        rows.get((fault.scope_type, fault.window_name))
        or blank_window_row(
            quota.provider_id,
            fault.scope_type,
            _skey(quota, fault.scope_type),
            fault.window_name,
            metric="tokens" if is_token_window_name(fault.window_name) else "requests",
            now_iso=now_iso,
        )
    )
    if fault.learned_limit is not None:
        row["limit_value"], row["source"] = fault.learned_limit, "learned_429"
    rem_req = header_remaining_requests(lower_headers(headers))
    if fault.blocked_until_utc is not None and not (
        rem_req is not None and rem_req > 0 and is_rpd_window(fault.window_name)
    ):
        row["blocked_until_utc"] = to_iso_utc(fault.blocked_until_utc)
        row["reset_at_utc"] = row.get("reset_at_utc") or row["blocked_until_utc"]
    row["tier_unavailable"] = bool(row.get("tier_unavailable")) or fault.tier_unavailable
    row["last_429_reason"], row["updated_at_utc"] = fault.reason, now_iso
    store.upsert_window(row)
    return {
        "category": fault.category,
        "window_name": fault.window_name,
        "scope_type": fault.scope_type,
        "blocked_until_utc": to_iso_utc(fault.blocked_until_utc),
        "retry_after_seconds": fault.retry_after_seconds,
        "learned_limit": fault.learned_limit,
        "tier_unavailable": fault.tier_unavailable,
        "reason": fault.reason,
    }


__all__ = [
    "QuotaFaultClassification",
    "apply_mapped_headers",
    "blank_window_row",
    "classify_quota_fault",
    "persist_classified_fault",
]
