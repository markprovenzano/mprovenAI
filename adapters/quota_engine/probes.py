"""Zero-token live quota status probes (for example OpenRouter GET /api/v1/key)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

from adapters.contract_parts.http_headers import (
    DEFAULT_USER_AGENT,
    merge_http_headers,
    scrub_resolved_secrets,
    scrub_resolved_secrets_in_payload,
)
from adapters.contract_parts.lineage import canonical_provider_key
from adapters.contracts import AdapterTransportError, SecretResolver, SecretValue, parse_secret_ref
from adapters.quota_engine.catalog import ProviderQuotaSpec
from adapters.quota_engine.clock_resets import (
    next_window_reset_utc,
    parse_duration_seconds,
    parse_iso_utc,
    to_iso_utc,
    utc_now,
)
from adapters.quota_engine.sqlite_store import RuntimeStateStore, blank_window_row
from adapters.secrets import build_default_secret_resolver_registry
from mprovenAI.harness.runtime_policy import redact_payload_values

if TYPE_CHECKING:
    from adapters.transport_parts.constants import HttpProbeCallable

# safety-invariant: bounded HTTP GET timeout for zero-token live quota status probes
DEFAULT_LIVE_PROBE_TIMEOUT_SECONDS = 10
_HTTP_OK_MIN, _HTTP_OK_MAX = 200, 299


def is_drain_session_active(session: Mapping[str, Any] | None, current: datetime) -> bool:
    """Return True while ``session`` is running ahead of its wake-buffer cutoff."""
    if not isinstance(session, Mapping) or str(session.get("status") or "").lower() != "running":
        return False
    ends = parse_iso_utc(str(session.get("ends_at_utc") or ""))
    buf = max(0, int(session.get("wake_buffer_seconds") or 0))
    return ends is None or current < (ends - timedelta(seconds=buf))


def _rewrite_secret_backend(secret_ref: str, preferred_backend: str | None) -> str:
    if not preferred_backend or not preferred_backend.strip():
        return secret_ref
    try:
        parsed = parse_secret_ref(secret_ref)
    except ValueError:
        return secret_ref
    return f"secret://{preferred_backend.strip()}/{parsed.scope}/{parsed.key_name}"


def _resolve_bearer_secret(
    secret_ref: str | None,
    *,
    secret_resolver: SecretResolver | None,
    preferred_secret_backend: str | None,
    secrets_catalog: Mapping[str, Any] | None,
) -> SecretValue | None:
    if not secret_ref or not secret_ref.strip():
        return None
    target_ref = _rewrite_secret_backend(secret_ref.strip(), preferred_secret_backend)
    if secret_resolver is None:
        resolver: SecretResolver = build_default_secret_resolver_registry(
            secrets_catalog=secrets_catalog
        )
    else:
        resolver = secret_resolver
    try:
        resolved = resolver.resolve(target_ref, environment="local")
    except (KeyError, PermissionError, ValueError, RuntimeError, OSError):
        return None
    return resolved if isinstance(resolved, SecretValue) and resolved.reveal().strip() else None


def _is_within_refresh_interval(
    store: RuntimeStateStore, provider_id: str, min_refresh_seconds: int, current: datetime
) -> bool:
    for row in store.list_windows(provider=provider_id, scope_type="account"):
        if row.get("source") != "live_probe":
            continue
        updated = parse_iso_utc(row.get("updated_at_utc"))
        if updated is not None and (current - updated).total_seconds() < min_refresh_seconds:
            return True
    return False


def _opt_num(raw: Any, *, as_int: bool = False) -> Any:
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return None
    return max(0, int(round(float(raw)))) if as_int else float(raw)


def _existing_active_usage(
    store: RuntimeStateStore, provider_id: str, window_name: str, current: datetime
) -> tuple[dict[str, Any], int, str | None]:
    existing = store.get_window(provider_id, "account", provider_id, window_name) or {}
    rst = parse_iso_utc(existing.get("reset_at_utc"))
    if rst is not None and current >= rst:
        return existing, 0, None
    return existing, int(existing.get("used_value") or 0), existing.get("reset_at_utc")


def _upsert_probe_row(
    store: RuntimeStateStore,
    pid: str,
    wname: str,
    fields: Mapping[str, Any],
    current: datetime,
) -> dict[str, Any]:
    row = blank_window_row(
        pid,
        "account",
        pid,
        wname,
        metric=str(fields.get("metric") or "requests"),
        limit=fields.get("limit"),
        now_iso=to_iso_utc(current) or "",
        source="live_probe",
    )
    keys = (
        "used_value",
        "reset_at_utc",
        "blocked_until_utc",
        "tier_unavailable",
        "last_429_reason",
    )
    row.update({k: fields[k] for k in keys if k in fields})
    store.upsert_window(row)
    return row


def _persist_openrouter_rpd(
    store: RuntimeStateStore,
    spec: ProviderQuotaSpec,
    data: Mapping[str, Any],
    windows_by_name: Mapping[str, Any],
    current: datetime,
) -> dict[str, Any] | None:
    rpd_spec = windows_by_name.get("free_rpd")
    if rpd_spec is None:
        return None
    ex, prev_u, prev_r = _existing_active_usage(
        store, spec.provider_id, rpd_spec.window_name, current
    )
    r_lim = _opt_num(data.get("limit_requests"), as_int=True)
    r_rem = _opt_num(data.get("limit_remaining_requests"), as_int=True)
    r_used = _opt_num(data.get("usage_daily_requests"), as_int=True)
    lim = r_lim if r_lim is not None else int(ex.get("limit_value") or rpd_spec.limit or 50)
    used = r_used if r_used is not None else (max(0, lim - r_rem) if r_rem is not None else prev_u)
    c_lim, c_rem = _opt_num(data.get("limit")), _opt_num(data.get("limit_remaining"))
    paid_zero = not bool(data.get("is_free_tier", spec.tier == "free")) and (
        c_rem is not None and c_rem <= 0.0
    )
    rst = prev_r or to_iso_utc(
        next_window_reset_utc(
            rpd_spec.reset_policy, now=current, tz_name=rpd_spec.timezone or spec.reset_timezone
        )
    )
    fields = {
        "metric": rpd_spec.metric,
        "limit": lim,
        "used_value": used,
        "reset_at_utc": rst,
        "blocked_until_utc": rst
        if ((lim and used >= lim) or paid_zero)
        else ex.get("blocked_until_utc"),
        "tier_unavailable": bool(paid_zero and c_lim is not None and c_lim <= 0.0),
        "last_429_reason": ex.get("last_429_reason"),
    }
    return _upsert_probe_row(store, spec.provider_id, rpd_spec.window_name, fields, current)


def _persist_openrouter_rpm(
    store: RuntimeStateStore,
    spec: ProviderQuotaSpec,
    data: Mapping[str, Any],
    windows_by_name: Mapping[str, Any],
    current: datetime,
) -> dict[str, Any] | None:
    rl = data.get("rate_limit")
    req_lim = _opt_num(rl.get("requests"), as_int=True) if isinstance(rl, Mapping) else None
    if req_lim is None or req_lim <= 0 or not isinstance(rl, Mapping):
        return None
    iv_s = parse_duration_seconds(rl.get("interval"))
    rpm_lim = int(round(req_lim * (60.0 / iv_s))) if iv_s and iv_s > 0 else req_lim
    rpm_spec = windows_by_name.get("free_rpm")
    wname = rpm_spec.window_name if rpm_spec else "free_rpm"
    ex, prev_u, prev_r = _existing_active_usage(store, spec.provider_id, wname, current)
    rst = prev_r or to_iso_utc(
        next_window_reset_utc("rolling_seconds", now=current, window_seconds=60)
    )
    fields = {
        "metric": "requests",
        "limit": rpm_lim,
        "used_value": prev_u,
        "reset_at_utc": rst,
        "blocked_until_utc": ex.get("blocked_until_utc"),
        "tier_unavailable": False,
        "last_429_reason": ex.get("last_429_reason"),
    }
    return _upsert_probe_row(store, spec.provider_id, wname, fields, current)


def _persist_openrouter_key_state(
    store: RuntimeStateStore, spec: ProviderQuotaSpec, payload: Mapping[str, Any], current: datetime
) -> list[dict[str, Any]]:
    data = payload.get("data") if isinstance(payload.get("data"), Mapping) else payload
    if not isinstance(data, Mapping):
        return []
    wins = {w.window_name: w for w in spec.account_windows}
    return [
        r
        for r in (
            _persist_openrouter_rpd(store, spec, data, wins, current),
            _persist_openrouter_rpm(store, spec, data, wins, current),
        )
        if r is not None
    ]


def _urllib_get_probe(
    url: str, headers: Mapping[str, str], timeout_seconds: int
) -> tuple[int, str]:
    parsed = urllib_parse.urlsplit(url.strip())
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"unsupported or invalid HTTP probe URL: {url!r}")
    req = urllib_request.Request(url, headers=dict(headers), method="GET")
    try:
        with urllib_request.urlopen(req, timeout=timeout_seconds) as resp:
            return int(getattr(resp, "status", _HTTP_OK_MIN)), resp.read().decode(
                "utf-8", errors="replace"
            )
    except urllib_error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp is not None else ""
        return int(exc.code), body
    except (TimeoutError, urllib_error.URLError) as exc:
        raise AdapterTransportError(
            f"live quota probe unreachable: {url}",
            failure_id="endpoint_unreachable",
            retryable=True,
        ) from exc


def _execute_probe_http(
    probe_url: str,
    *,
    secret: SecretValue | None,
    http_transport: HttpProbeCallable | None,
    timeout_seconds: int,
) -> tuple[Mapping[str, Any] | None, int | None, str | None]:
    extra = {"Authorization": f"Bearer {secret.reveal()}"} if secret is not None else None
    headers = merge_http_headers(
        {"Accept": "application/json"}, extra, user_agent=DEFAULT_USER_AGENT
    )
    secs = (secret,) if secret is not None else ()
    try:
        if http_transport is not None:
            resp = http_transport(probe_url, headers, max(1, int(timeout_seconds)))
            code, body = int(resp.status_code), str(resp.body)
        else:
            code, body = _urllib_get_probe(probe_url, headers, max(1, int(timeout_seconds)))
    except (AdapterTransportError, OSError, ValueError) as exc:
        return (
            None,
            None,
            str(redact_payload_values(scrub_resolved_secrets(str(exc), secs), redact_pii=True))[
                :200
            ],
        )
    if not (_HTTP_OK_MIN <= code <= _HTTP_OK_MAX):
        det = f"HTTP {code}: {scrub_resolved_secrets(body[:160], secs)}".strip(": ")
        return None, code, str(redact_payload_values(det, redact_pii=True))
    try:
        parsed = json.loads(body)
    except (TypeError, json.JSONDecodeError):
        return None, code, "live probe response body is non-JSON"
    if not isinstance(parsed, Mapping):
        return None, code, "live probe response expected JSON object"
    redacted = redact_payload_values(
        scrub_resolved_secrets_in_payload(parsed, secs), redact_pii=True
    )
    return (redacted if isinstance(redacted, Mapping) else {}), code, None


def probe_provider_live_quota(  # noqa: PLR0913
    spec: ProviderQuotaSpec,
    *,
    store: RuntimeStateStore,
    secret_ref: str | None = None,
    secret_resolver: SecretResolver | None = None,
    preferred_secret_backend: str | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    http_transport: HttpProbeCallable | None = None,
    timeout_seconds: int = DEFAULT_LIVE_PROBE_TIMEOUT_SECONDS,
    now: datetime | float | int | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Execute one cataloged zero-token live quota probe and persist ``source='live_probe'``."""
    probe, current = spec.live_status_probe, utc_now(now)
    if probe is None:
        return {"provider": spec.provider_id, "status": "unsupported", "updated_windows": []}
    if not force and _is_within_refresh_interval(
        store, spec.provider_id, probe.min_refresh_interval_seconds, current
    ):
        return {"provider": spec.provider_id, "status": "cached", "updated_windows": []}
    secret: SecretValue | None = None
    if probe.auth_mode == "bearer":
        secret = _resolve_bearer_secret(
            secret_ref,
            secret_resolver=secret_resolver,
            preferred_secret_backend=preferred_secret_backend,
            secrets_catalog=secrets_catalog,
        )
        if secret is None:
            return {"provider": spec.provider_id, "status": "missing_secret", "updated_windows": []}
    payload, code, err = _execute_probe_http(
        probe.url, secret=secret, http_transport=http_transport, timeout_seconds=timeout_seconds
    )
    if err is not None or payload is None:
        return {
            "provider": spec.provider_id,
            "status": "error",
            "http_status": code,
            "detail": err,
            "updated_windows": [],
        }
    updated = _persist_openrouter_key_state(store, spec, payload, current)
    return dict(
        redact_payload_values(
            {
                "provider": spec.provider_id,
                "status": "ok",
                "http_status": code,
                "updated_windows": updated,
            },
            redact_pii=True,
        )
    )


def resolve_slot_provider_and_model(
    slot: Mapping[str, Any] | str, upstream_model: str | None
) -> tuple[str, str]:
    """Extract canonical ``(provider, upstream_model)`` from a catalog mapping or string."""
    if not isinstance(slot, Mapping):
        return str(slot or "").strip().lower(), str(upstream_model or "").strip()
    raw_p = str(slot.get("provider") or "").strip()
    sid = str(slot.get("model_id") or slot.get("slot_id") or "").strip() or None
    ep = str(slot.get("endpoint_url") or "").strip() or None
    prov = canonical_provider_key(raw_p, slot_id=sid, endpoint_url=ep) or raw_p.lower()
    return prov, str(upstream_model or slot.get("upstream_model") or sid or "").strip()


def attach_quota_doctor_report(
    report: dict[str, Any],
    models_catalog: Mapping[str, Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Attach a read-only ``quota_engine`` visibility table (delegates to ``report.py``)."""
    from adapters.quota_engine.report import attach_quota_doctor_report as _attach  # noqa: PLC0415

    return _attach(report, models_catalog=models_catalog, **kwargs)


__all__ = [
    "DEFAULT_LIVE_PROBE_TIMEOUT_SECONDS",
    "attach_quota_doctor_report",
    "is_drain_session_active",
    "probe_provider_live_quota",
    "resolve_slot_provider_and_model",
]
