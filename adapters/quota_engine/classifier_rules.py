"""Pure regex, header-reset, and per-request payload-limit helpers for the quota classifier."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from adapters.quota_engine.catalog import QuotaWindowSpec
from adapters.quota_engine.clock_resets import (
    parse_iso_utc,
    parse_provider_reset_header,
    to_iso_utc,
)

HTTP_PAYMENT_REQUIRED = 402
TOKENS_PER_NEURON = 10  # safety-invariant: shared neuron-to-token conversion factor
SHORT_HEADER_CEILING_SECONDS = 3600  # safety-invariant: short vs daily reset boundary
PAYLOAD_COOLDOWN_SECONDS = 60  # safety-invariant: bounded per-request token ceiling backoff
PAYLOAD_RETRY_AFTER_MAX_SECONDS = 120  # safety-invariant: max Retry-After on payload ceiling
MIN_BURST_COOLDOWN_SECONDS = 60  # safety-invariant: minimum transient burst backoff
MAX_BURST_COOLDOWN_SECONDS = 300  # safety-invariant: maximum transient burst backoff

TIER_UNAVAILABLE_RE = re.compile(
    r"payment required|insufficient credits|insufficient balance|credit balance|"
    r"free tier is not available|not available on the free tier|quota limit is 0|"
    r'limit: 0|"limit":\s*0|limit=0',
    re.IGNORECASE,
)
BILLING_PROSE_RE = re.compile(r"\bbilling\b", re.IGNORECASE)
URL_RE = re.compile(r"https?://[^\s\"'<>)]+", re.IGNORECASE)
RELATIVE_URL_PATH_RE = re.compile(
    r"(?:^|(?<=[\s(\[\"'=,:]))/[a-z0-9._~-]+(?:/[a-z0-9._~-]+)*", re.IGNORECASE
)
LONG_WINDOW_RE = re.compile(
    r"4006|daily neuron|neurons per day|per day|daily limit|daily quota|daily cap|"
    r"requests per day|tokens per day|monthly limit|monthly quota|trial limit|"
    r"trial calls|resets tomorrow|exceeded your current quota|\b(?:rpd|tpd)\b",
    re.IGNORECASE,
)
SHORT_WINDOW_RE = re.compile(
    r"per minute|requests per minute|tokens per minute|output tokens per minute|"
    r"token rate limit|rate limit reached|\b(?:rpm|tpm|otpm)\b",
    re.IGNORECASE,
)
PAYLOAD_LIMIT_RE = re.compile(
    r"request too large|expected output tokens exceed|output tokens per minute|"
    r"\botpm\b|\blimit\s+[0-9][0-9,]*\s*,\s*requested\s+[0-9][0-9,]*",
    re.IGNORECASE,
)
LEARNED_LIMIT_RE = re.compile(r"\blimit\s*[:=]?\s*([1-9][0-9,]*)", re.IGNORECASE)


def strip_urls(text: str) -> str:
    """Remove http/https URLs and relative URL paths so doc links stay off billing heuristics."""
    return RELATIVE_URL_PATH_RE.sub(" ", URL_RE.sub(" ", text))


def lower_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    """Return a stripped lowercase key/value view of non-empty HTTP response headers."""
    if not isinstance(headers, Mapping):
        return {}
    return {str(k).strip().lower(): str(v).strip() for k, v in headers.items() if str(v).strip()}


def header_remaining_requests(lower: Mapping[str, str]) -> int | None:
    """Parse ``x-ratelimit-remaining-requests`` as a non-negative integer when present."""
    raw = lower.get("x-ratelimit-remaining-requests")
    return int(raw) if raw and raw.isdigit() else None


def is_rpd_window(window_name: str) -> bool:
    """Return True when ``window_name`` designates a daily request-per-day window."""
    low = window_name.strip().lower()
    return low in {"rpd", "free_rpd"} or low.endswith("_rpd")


def extract_header_reset(headers: Mapping[str, str] | None, now: datetime) -> datetime | None:
    """Extract authoritative block reset timestamp without using open remaining-window clocks."""
    lower = lower_headers(headers)
    if (ra := lower.get("retry-after")) and (dt := parse_provider_reset_header(ra, now=now)):
        return dt
    pairs = (
        ("x-ratelimit-reset-requests", "x-ratelimit-remaining-requests"),
        ("x-ratelimit-reset-tokens", "x-ratelimit-remaining-tokens"),
    )
    for reset_key, rem_key in pairs:
        rem = lower.get(rem_key)
        if rem is not None and rem != "0":
            continue
        if (raw := lower.get(reset_key)) and (dt := parse_provider_reset_header(raw, now=now)):
            return dt
    return None


def extract_body_limit(text: str) -> int | None:
    """Extract positive integer ``Limit <N>`` ceiling from a 429 payload-size error body."""
    if (match := LEARNED_LIMIT_RE.search(text)) is None:
        return None
    digits = match.group(1).replace(",", "")
    return int(digits) if digits.isdigit() else None


def payload_target_reset(
    retry_after_dt: datetime | None,
    header_reset: datetime | None,
    spec: QuotaWindowSpec | None,
    current: datetime,
) -> datetime:
    """Compute bounded short cooldown for per-request token ceiling (OTPM/TPM) 429 responses."""
    if retry_after_dt is not None:
        ra_s = (retry_after_dt - current).total_seconds()
        if 0 <= ra_s <= PAYLOAD_RETRY_AFTER_MAX_SECONDS:
            return retry_after_dt
    if header_reset is not None:
        hw_s = (header_reset - current).total_seconds()
        if 0 < hw_s <= PAYLOAD_COOLDOWN_SECONDS:
            return header_reset
    secs = min(
        PAYLOAD_COOLDOWN_SECONDS,
        spec.window_seconds if spec and spec.window_seconds else PAYLOAD_COOLDOWN_SECONDS,
    )
    return current + timedelta(seconds=secs)


OUTPUT_TOKEN_LIMIT_RE = re.compile(
    r"\botpm\b|output tokens per minute|expected output tokens", re.IGNORECASE
)


def is_token_window_name(window_name: str) -> bool:
    """Return True when ``window_name`` designates a token-metered window."""
    low = window_name.strip().lower()
    return low in {"tpm", "otpm", "tpd"} or "token" in low or low.endswith("_tpm")


def _persisted_token_row_if_extra(
    persisted: Mapping[str, Any],
    scope_type: str,
    specs: Mapping[tuple[str, str], QuotaWindowSpec],
    current: datetime,
) -> tuple[QuotaWindowSpec | None, Mapping[str, Any]] | None:
    wname = str(persisted.get("window_name") or "")
    if (scope_type, wname) in specs:
        return None
    if str(persisted.get("metric") or "") != "tokens" and not is_token_window_name(wname):
        return None
    rst = parse_iso_utc(persisted.get("reset_at_utc"))
    used = 0 if (rst is not None and current >= rst) else int(persisted.get("used_value") or 0)
    return None, {**persisted, "used_value": used}


def _collect_token_window_rows(
    engine: Any, quota: Any, current: datetime
) -> list[tuple[QuotaWindowSpec | None, Mapping[str, Any]]]:
    all_specs = [
        *[("account", w) for w in quota.account_windows],
        *[("model", w) for w in quota.model_windows],
    ]
    specs = {
        (sc, spec.window_name): spec
        for sc, spec in all_specs
        if spec.metric == "tokens" or is_token_window_name(spec.window_name)
    }
    rows: list[tuple[QuotaWindowSpec | None, Mapping[str, Any]]] = [
        (spec, engine.refresh_window(quota, sc, spec, current)) for (sc, _wn), spec in specs.items()
    ]
    for st, skey in (("account", quota.provider_id), ("model", quota.upstream_model)):
        for persisted in engine.store.list_windows(
            provider=quota.provider_id, scope_type=st, scope_key=skey
        ):
            if extra := _persisted_token_row_if_extra(persisted, st, specs, current):
                rows.append(extra)
    return rows


def compute_clamped_max_tokens(
    engine: Any,
    quota: Any,
    requested_max_tokens: int,
    *,
    estimated_input_tokens: int = 0,
    current: datetime,
) -> int:
    """Dynamically clamp outbound ``max_tokens`` within SQLite learned and catalog token limits."""
    req_cap = int(requested_max_tokens)
    if req_cap <= 0 or quota.limit_scope == "unlimited":
        return req_cap
    est_in = max(0, int(estimated_input_tokens))
    tightest: int | None = None
    for spec, row in _collect_token_window_rows(engine, quota, current):
        raw_lim = row.get("limit_value")
        lim = (
            raw_lim
            if isinstance(raw_lim, int) and raw_lim > 0
            else (spec.limit if spec and spec.limit and spec.limit > 0 else None)
        )
        if lim is None:
            continue
        used = max(0, int(row.get("used_value") or 0))
        budget = max(1, lim - used)
        is_output_only = bool(OUTPUT_TOKEN_LIMIT_RE.search(str(row.get("last_429_reason") or "")))
        cap = budget if is_output_only else max(1, budget - est_in)
        tightest = cap if tightest is None else min(tightest, cap)
    return min(req_cap, tightest) if tightest is not None else req_cap


def _apply_header_limit(row: dict[str, Any], lim_s: str | None) -> bool:
    existing = row.get("limit_value")
    learned = (
        existing
        if row.get("source") == "learned_429" and isinstance(existing, int) and existing > 0
        else None
    )
    if not (lim_s and lim_s.isdigit()):
        return learned is not None
    hdr_lim = int(lim_s)
    if learned is not None and learned < hdr_lim:
        return True
    row["limit_value"] = hdr_lim
    return False


def update_row_from_header_fields(
    row: dict[str, Any], fields: Mapping[str, str], current: datetime
) -> bool:
    """Apply mapped header fields, returning True when a tighter learned_429 cap was kept."""
    kept_learned = _apply_header_limit(row, fields.get("limit"))
    if (rst_s := fields.get("reset")) and (dt := parse_provider_reset_header(rst_s, now=current)):
        row["reset_at_utc"] = to_iso_utc(dt)
    if (rem_s := fields.get("remaining")) and rem_s.isdigit():
        rem, lim = int(rem_s), row.get("limit_value")
        if not kept_learned and isinstance(lim, int) and lim >= 0:
            row["used_value"] = max(0, lim - rem)
        if rem == 0 and row.get("reset_at_utc"):
            row["blocked_until_utc"] = row["reset_at_utc"]
        elif rem > 0 and not kept_learned:
            row["blocked_until_utc"] = None
    return kept_learned


def clamp_request_max_tokens(
    request: Any,
    *,
    estimated_input_tokens: int = 0,
    engine: Any = None,
) -> int:
    """Clamp outbound ``max_tokens`` dynamically from ``UnifiedQuotaEngine`` learned limits."""
    from adapters.quota_engine.compat_bridge import (  # noqa: PLC0415
        request_slot_payload,
        shared_quota_engine,
    )
    from adapters.quota_parts.buckets import is_loopback_endpoint  # noqa: PLC0415

    req_cap = int(getattr(request, "max_output_tokens", 0) or 0)
    if req_cap <= 0 or is_loopback_endpoint(getattr(request, "endpoint_url", None)):
        return req_cap
    return (engine or shared_quota_engine()).resolve_outbound_max_tokens(
        request_slot_payload(request),
        req_cap,
        upstream_model=getattr(request, "effective_model_name", None),
        estimated_input_tokens=estimated_input_tokens,
    )


def neurons_to_max_tokens(neurons: int) -> int:
    """Convert a positive neuron budget into its matching intra-sweep ``max_total_tokens`` cap."""
    return max(1, int(neurons) * TOKENS_PER_NEURON)


def window_usage_delta(
    spec: QuotaWindowSpec,
    *,
    count_req: bool,
    tokens: int,
    completion_tokens: int = 0,
    last_429_reason: str | None = None,
) -> int:
    """Compute metered increment for one window spec from request and token counts."""
    if spec.metric == "requests":
        return 1 if count_req else 0
    if spec.metric == "tokens":
        if completion_tokens > 0 and OUTPUT_TOKEN_LIMIT_RE.search(str(last_429_reason or "")):
            return completion_tokens
        return tokens
    if spec.metric == "neurons":
        if not count_req and tokens <= 0:
            return 0
        return max(1, tokens // TOKENS_PER_NEURON) if tokens > 0 else 1
    return 0


__all__ = [
    "BILLING_PROSE_RE",
    "HTTP_PAYMENT_REQUIRED",
    "LEARNED_LIMIT_RE",
    "LONG_WINDOW_RE",
    "MAX_BURST_COOLDOWN_SECONDS",
    "MIN_BURST_COOLDOWN_SECONDS",
    "OUTPUT_TOKEN_LIMIT_RE",
    "PAYLOAD_COOLDOWN_SECONDS",
    "PAYLOAD_LIMIT_RE",
    "PAYLOAD_RETRY_AFTER_MAX_SECONDS",
    "RELATIVE_URL_PATH_RE",
    "SHORT_HEADER_CEILING_SECONDS",
    "SHORT_WINDOW_RE",
    "TIER_UNAVAILABLE_RE",
    "TOKENS_PER_NEURON",
    "URL_RE",
    "clamp_request_max_tokens",
    "compute_clamped_max_tokens",
    "extract_body_limit",
    "extract_header_reset",
    "header_remaining_requests",
    "is_rpd_window",
    "is_token_window_name",
    "lower_headers",
    "neurons_to_max_tokens",
    "payload_target_reset",
    "strip_urls",
    "update_row_from_header_fields",
    "window_usage_delta",
]
