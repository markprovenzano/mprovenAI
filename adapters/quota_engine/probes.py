"""Zero-token live quota status probes (for example OpenRouter GET /api/v1/key)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any

from adapters.contracts import AdapterTransportError, SecretResolver, SecretValue, parse_secret_ref
from adapters.quota_engine.catalog import ProviderQuotaSpec
from adapters.quota_engine.clock_resets import (
    next_window_reset_utc,
    parse_duration_seconds,
    parse_iso_utc,
    to_iso_utc,
    utc_now,
)
from adapters.quota_engine.sqlite_store import RuntimeStateStore
from mprovenAI.harness.runtime_policy import redact_payload_values

if TYPE_CHECKING:
    from adapters.transport_parts.constants import HttpProbeCallable

# safety-invariant: bounded HTTP GET timeout for zero-token live quota status probes
DEFAULT_LIVE_PROBE_TIMEOUT_SECONDS = 10
_HTTP_OK_MIN, _HTTP_OK_MAX = 200, 299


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
        from adapters.secrets import build_default_secret_resolver_registry  # noqa: PLC0415

        resolver: SecretResolver = build_default_secret_resolver_registry(
            secrets_catalog=secrets_catalog
        )
    else:
        resolver = secret_resolver
    try:
        resolved = resolver.resolve(target_ref, environment="local")
    except (KeyError, PermissionError, ValueError, RuntimeError, OSError):
        return None
    if isinstance(resolved, SecretValue) and resolved.reveal().strip():
        return resolved
    return None


def _is_within_refresh_interval(
    store: RuntimeStateStore,
    provider_id: str,
    min_refresh_seconds: int,
    current: datetime,
) -> bool:
    for row in store.list_windows(provider=provider_id, scope_type="account"):
        if row.get("source") != "live_probe":
            continue
        updated = parse_iso_utc(row.get("updated_at_utc"))
        if updated is not None and (current - updated).total_seconds() < min_refresh_seconds:
            return True
    return False


def _opt_int(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int | float):
        return max(0, int(round(float(raw))))
    return None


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
    limit_val = _opt_int(data.get("limit_requests")) or rpd_spec.limit or 50
    remaining = _opt_int(data.get("limit_remaining_requests"))
    usage = _opt_int(data.get("usage_daily_requests"))
    if usage is None and remaining is not None:
        usage = max(0, limit_val - remaining)
    if usage is None and bool(data.get("is_free_tier", spec.tier == "free")):
        usage = _opt_int(data.get("usage_daily")) or 0
    if usage is None:
        return None
    reset_at = next_window_reset_utc(
        rpd_spec.reset_policy, now=current, tz_name=rpd_spec.timezone or spec.reset_timezone
    )
    row = {
        "provider": spec.provider_id,
        "scope_type": "account",
        "scope_key": spec.provider_id,
        "window_name": rpd_spec.window_name,
        "metric": rpd_spec.metric,
        "limit_value": limit_val,
        "used_value": usage,
        "reset_at_utc": to_iso_utc(reset_at),
        "blocked_until_utc": to_iso_utc(reset_at) if limit_val and usage >= limit_val else None,
        "source": "live_probe",
        "tier_unavailable": False,
        "last_429_reason": None,
        "updated_at_utc": to_iso_utc(current) or "",
    }
    store.upsert_window(row)
    return row


def _persist_openrouter_rpm(
    store: RuntimeStateStore,
    spec: ProviderQuotaSpec,
    data: Mapping[str, Any],
    windows_by_name: Mapping[str, Any],
    current: datetime,
) -> dict[str, Any] | None:
    rate_limit = data.get("rate_limit")
    if not isinstance(rate_limit, Mapping):
        return None
    req_lim = _opt_int(rate_limit.get("requests"))
    if req_lim is None or req_lim <= 0:
        return None
    interval_s = parse_duration_seconds(rate_limit.get("interval"))
    rpm_limit = (
        int(round(req_lim * (60.0 / interval_s))) if interval_s and interval_s > 0 else req_lim
    )
    rpm_spec = windows_by_name.get("free_rpm")
    row = {
        "provider": spec.provider_id,
        "scope_type": "account",
        "scope_key": spec.provider_id,
        "window_name": rpm_spec.window_name if rpm_spec else "free_rpm",
        "metric": "requests",
        "limit_value": rpm_limit,
        "used_value": 0,
        "reset_at_utc": to_iso_utc(
            next_window_reset_utc("rolling_seconds", now=current, window_seconds=60)
        ),
        "blocked_until_utc": None,
        "source": "live_probe",
        "tier_unavailable": False,
        "last_429_reason": None,
        "updated_at_utc": to_iso_utc(current) or "",
    }
    store.upsert_window(row)
    return row


def _persist_openrouter_key_state(
    store: RuntimeStateStore,
    spec: ProviderQuotaSpec,
    payload: Mapping[str, Any],
    current: datetime,
) -> list[dict[str, Any]]:
    data = payload.get("data") if isinstance(payload.get("data"), Mapping) else payload
    if not isinstance(data, Mapping):
        return []
    windows_by_name = {w.window_name: w for w in spec.account_windows}
    rows = [
        row
        for row in (
            _persist_openrouter_rpd(store, spec, data, windows_by_name, current),
            _persist_openrouter_rpm(store, spec, data, windows_by_name, current),
        )
        if row is not None
    ]
    return rows


def _execute_probe_http(
    probe_url: str,
    *,
    secret: SecretValue | None,
    http_transport: HttpProbeCallable | None,
    timeout_seconds: int,
) -> tuple[Mapping[str, Any] | None, int | None, str | None]:
    from adapters.transport import (  # noqa: PLC0415
        DEFAULT_USER_AGENT,
        merge_http_headers,
        urllib_http_get_probe,
    )
    from adapters.transport_parts.endpoint_vars import (  # noqa: PLC0415
        scrub_resolved_secrets,
        scrub_resolved_secrets_in_payload,
    )

    transport = http_transport or urllib_http_get_probe
    extra = {"Authorization": f"Bearer {secret.reveal()}"} if secret is not None else None
    headers = merge_http_headers(
        {"Accept": "application/json"}, extra, user_agent=DEFAULT_USER_AGENT
    )
    resolved_list = (secret,) if secret is not None else ()
    try:
        response = transport(probe_url, headers, max(1, int(timeout_seconds)))
    except (AdapterTransportError, OSError, ValueError) as exc:
        scrubbed = scrub_resolved_secrets(str(exc), resolved_list)
        return None, None, str(redact_payload_values(scrubbed, redact_pii=True))[:200]
    code = int(response.status_code)
    if not (_HTTP_OK_MIN <= code <= _HTTP_OK_MAX):
        excerpt = scrub_resolved_secrets(response.body[:160], resolved_list)
        detail = f"HTTP {code}: {excerpt}".strip(": ")
        return None, code, str(redact_payload_values(detail, redact_pii=True))
    try:
        parsed = json.loads(response.body)
    except (TypeError, json.JSONDecodeError):
        return None, code, "live probe response body is non-JSON"
    if not isinstance(parsed, Mapping):
        return None, code, "live probe response expected JSON object"
    scrubbed_payload = scrub_resolved_secrets_in_payload(parsed, resolved_list)
    redacted = redact_payload_values(scrubbed_payload, redact_pii=True)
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
    probe = spec.live_status_probe
    current = utc_now(now)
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
            return {
                "provider": spec.provider_id,
                "status": "missing_secret",
                "updated_windows": [],
            }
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
    from adapters.model_check_parts.model_lineage import canonical_provider_key  # noqa: PLC0415

    raw_p = str(slot.get("provider") or "").strip()
    sid = str(slot.get("model_id") or slot.get("slot_id") or "").strip() or None
    ep = str(slot.get("endpoint_url") or "").strip() or None
    prov = canonical_provider_key(raw_p, slot_id=sid, endpoint_url=ep) or raw_p.lower()
    return prov, str(upstream_model or slot.get("upstream_model") or sid or "").strip()


def is_drain_session_active(session: Mapping[str, Any] | None, current: datetime) -> bool:
    """Return True while ``session`` is running ahead of its wake-buffer cutoff."""
    if not isinstance(session, Mapping) or str(session.get("status") or "").lower() != "running":
        return False
    ends = parse_iso_utc(str(session.get("ends_at_utc") or ""))
    if ends is None:
        return True
    from datetime import timedelta  # noqa: PLC0415

    buf = max(0, int(session.get("wake_buffer_seconds") or 0))
    return current < (ends - timedelta(seconds=buf))


def attach_quota_doctor_report(
    report: dict[str, Any],
    models_catalog: Mapping[str, Any] | None = None,
    *,
    engine: Any | None = None,
    now: datetime | float | int | None = None,
) -> dict[str, Any]:
    """Attach a read-only ``quota_engine`` visibility table onto a doctor report."""
    from adapters.quota_engine.compat_bridge import shared_quota_engine  # noqa: PLC0415
    from adapters.quota_engine.report import build_quota_report_payload  # noqa: PLC0415

    active_engine = engine or shared_quota_engine()
    report["quota_engine"] = build_quota_report_payload(
        active_engine, models_catalog=models_catalog, now=now
    )
    report["catalogs_mutated"] = False
    return report


__all__ = [
    "DEFAULT_LIVE_PROBE_TIMEOUT_SECONDS",
    "attach_quota_doctor_report",
    "is_drain_session_active",
    "probe_provider_live_quota",
    "resolve_slot_provider_and_model",
]
