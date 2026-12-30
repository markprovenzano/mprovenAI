"""4-way HTTP 429 / 402 quota fault classifier with learned-limit and calendar reset support."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from adapters.quota_engine.catalog import EffectiveModelQuota, QuotaWindowSpec, ScarcityPolicy
from adapters.quota_engine.clock_resets import (
    next_window_reset_utc,
    parse_provider_reset_header,
    to_iso_utc,
    utc_now,
)
from adapters.quota_engine.sqlite_store import RuntimeStateStore, blank_window_row
from mprovenAI.harness.runtime_policy import redact_sensitive_text

_HTTP_PAYMENT_REQUIRED = 402
_SHORT_HEADER_CEILING_SECONDS = 3600  # safety-invariant: short vs daily reset boundary
_MIN_BURST_COOLDOWN_SECONDS = 60  # safety-invariant: minimum transient burst backoff
_MAX_BURST_COOLDOWN_SECONDS = 300  # safety-invariant: maximum transient burst backoff

_TIER_UNAVAILABLE_RE = re.compile(
    r"payment required|insufficient credits|insufficient balance|billing|credit balance|"
    r"free tier is not available|not available on the free tier|quota limit is 0|"
    r'limit: 0|"limit":\s*0|limit=0',
    re.IGNORECASE,
)
_LONG_WINDOW_RE = re.compile(
    r"4006|daily neuron|neurons per day|per day|daily limit|daily quota|daily cap|"
    r"requests per day|tokens per day|monthly limit|monthly quota|trial limit|"
    r"trial calls|resets tomorrow|exceeded your current quota|\b(?:rpd|tpd)\b",
    re.IGNORECASE,
)
_SHORT_WINDOW_RE = re.compile(
    r"per minute|requests per minute|tokens per minute|token rate limit|"
    r"rate limit reached|\b(?:rpm|tpm)\b",
    re.IGNORECASE,
)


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


def _extract_header_reset(headers: Mapping[str, str] | None, now: datetime) -> datetime | None:
    if not isinstance(headers, Mapping):
        return None
    lower = {str(k).strip().lower(): str(v).strip() for k, v in headers.items() if str(v).strip()}
    for key in ("retry-after", "x-ratelimit-reset-requests", "x-ratelimit-reset-tokens"):
        if (raw := lower.get(key)) and (parsed := parse_provider_reset_header(raw, now=now)):
            return parsed
    return None


def _find_window(
    quota: EffectiveModelQuota, *, long_window: bool, prefer_tokens: bool = False
) -> tuple[str, QuotaWindowSpec | None]:
    long_policies = {"calendar_midnight_tz", "calendar_month_utc"}
    candidates: list[tuple[str, QuotaWindowSpec]] = [("model", w) for w in quota.model_windows] + [
        ("account", w) for w in quota.account_windows
    ]
    matched = [
        pair for pair in candidates if (pair[1].reset_policy in long_policies) == long_window
    ]
    if prefer_tokens:
        for pair in matched:
            if pair[1].metric == "tokens":
                return pair
    return matched[0] if matched else (candidates[0] if candidates else ("model", None))


def _is_tier_unavailable(status_code: int | None, lowered_body: str) -> bool:
    return status_code == _HTTP_PAYMENT_REQUIRED or bool(_TIER_UNAVAILABLE_RE.search(lowered_body))


def _is_long_window_signal(lowered_body: str, header_wait_s: float | None) -> bool:
    return bool(_LONG_WINDOW_RE.search(lowered_body)) or (
        header_wait_s is not None and header_wait_s >= _SHORT_HEADER_CEILING_SECONDS
    )


def _is_short_window_signal(lowered_body: str, header_wait_s: float | None) -> bool:
    return bool(_SHORT_WINDOW_RE.search(lowered_body)) or (
        header_wait_s is not None and 0 <= header_wait_s < _SHORT_HEADER_CEILING_SECONDS
    )


def _default_scope(quota: EffectiveModelQuota) -> str:
    return "account" if quota.limit_scope == "account_wide" else "model"


def _classify_long_window(
    quota: EffectiveModelQuota, header_reset: datetime | None, current: datetime, redacted: str
) -> QuotaFaultClassification:
    scope, spec = _find_window(quota, long_window=True)
    wname = spec.window_name if spec else "rpd"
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
    )
    target = target or (current + timedelta(hours=1))
    wait_s = max(1, int((target - current).total_seconds()))
    return QuotaFaultClassification(
        "long_window_exhausted",
        wname,
        scope,
        target,
        wait_s,
        None,
        False,
        redacted or "long_window_exhausted",
    )


def _classify_short_window(  # noqa: PLR0913
    quota: EffectiveModelQuota,
    *,
    lowered: str,
    header_reset: datetime | None,
    used_by_window: Mapping[str, int] | None,
    current: datetime,
    redacted: str,
) -> QuotaFaultClassification:
    prefer_tokens = "token" in lowered or "tpm" in lowered
    scope, spec = _find_window(quota, long_window=False, prefer_tokens=prefer_tokens)
    wname = spec.window_name if spec else ("tpm" if prefer_tokens else "rpm")
    target = header_reset or (
        current + timedelta(seconds=spec.window_seconds if spec and spec.window_seconds else 60)
    )
    wait_s = max(1, int((target - current).total_seconds()))
    learned: int | None = None
    if isinstance(used_by_window, Mapping):
        used = int(used_by_window.get(wname) or 0)
        if used > 0 and (spec is None or spec.limit is None or used < spec.limit):
            learned = used
    return QuotaFaultClassification(
        "short_window_exhausted",
        wname,
        scope,
        target,
        wait_s,
        learned,
        False,
        redacted or "short_window_exhausted",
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
    redacted = redact_sensitive_text(str(error_body or "").strip(), redact_pii=True)[:200]
    lowered = redacted.lower()
    if _is_tier_unavailable(status_code, lowered):
        return QuotaFaultClassification(
            "tier_unavailable",
            "tier_access",
            _default_scope(effective_quota),
            None,
            0,
            0,
            True,
            redacted or "tier_unavailable",
        )
    header_reset = _extract_header_reset(headers, current)
    header_wait_s = max(0.0, (header_reset - current).total_seconds()) if header_reset else None
    if _is_long_window_signal(lowered, header_wait_s):
        return _classify_long_window(effective_quota, header_reset, current, redacted)
    if _is_short_window_signal(lowered, header_wait_s):
        return _classify_short_window(
            effective_quota,
            lowered=lowered,
            header_reset=header_reset,
            used_by_window=used_by_window,
            current=current,
            redacted=redacted,
        )
    base_burst = int((scarcity_policy or ScarcityPolicy()).default_upstream_burst_cooldown_seconds)
    clamped = max(_MIN_BURST_COOLDOWN_SECONDS, min(_MAX_BURST_COOLDOWN_SECONDS, base_burst))
    scope, spec = _find_window(effective_quota, long_window=False)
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


def _skey(quota: EffectiveModelQuota, scope_type: str) -> str:
    return quota.provider_id if scope_type == "account" else quota.upstream_model


def _update_row_from_header_fields(
    row: dict[str, Any], fields: Mapping[str, str], current: datetime
) -> None:
    if (lim_s := fields.get("limit")) and lim_s.isdigit():
        row["limit_value"] = int(lim_s)
    if (rst_s := fields.get("reset")) and (dt := parse_provider_reset_header(rst_s, now=current)):
        row["reset_at_utc"] = to_iso_utc(dt)
    if (rem_s := fields.get("remaining")) and rem_s.isdigit():
        rem, lim = int(rem_s), row.get("limit_value")
        if isinstance(lim, int) and lim >= 0:
            row["used_value"] = max(0, lim - rem)
        if rem == 0 and row.get("reset_at_utc"):
            row["blocked_until_utc"] = row["reset_at_utc"]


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
    lower = {str(k).strip().lower(): str(v).strip() for k, v in headers.items()}
    grouped: dict[tuple[str, str], dict[str, str]] = {}
    for hname, mspec in quota.header_mapping.items():
        if val := lower.get(hname):
            grouped.setdefault((mspec.scope, mspec.window_name), {})[mspec.field] = val
    now_iso = to_iso_utc(current) or ""
    for (st, wname), fields in grouped.items():
        metric = "tokens" if "tpm" in wname else "requests"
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
        _update_row_from_header_fields(row, fields, current)
        row["source"], row["updated_at_utc"] = "live_header", now_iso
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
            now_iso=now_iso,
        )
    )
    if fault.learned_limit is not None:
        row["limit_value"], row["source"] = fault.learned_limit, "learned_429"
    if fault.blocked_until_utc is not None:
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
