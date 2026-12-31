"""Redacted table and Morning Brief Markdown formatters for doctor --quota and drain."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime, tzinfo
from typing import Any

from adapters.model_check_parts.model_lineage import canonical_provider_key
from adapters.quota_engine.catalog import QuotaWindowSpec
from adapters.quota_engine.clock_resets import (
    format_reset_countdown_local,
    next_window_reset_utc,
    parse_iso_utc,
    to_iso_utc,
)
from adapters.quota_engine.drain.modes import (
    format_drain_plan,
    format_morning_brief_markdown,
    write_morning_brief_file,
)
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_engine.probes import probe_provider_live_quota, resolve_slot_provider_and_model
from mprovenAI.harness.runtime_policy import redact_payload_values


def _window_status(row: Mapping[str, Any], limit: int | None, current: datetime) -> str:
    if row.get("tier_unavailable"):
        return "tier_unavailable"
    blocked = parse_iso_utc(row.get("blocked_until_utc"))
    if blocked is not None and blocked > current:
        return "blocked"
    used = int(row.get("used_value") or 0)
    if limit is not None and used >= limit:
        return "exhausted"
    return "open"


def _build_display_row(  # noqa: PLR0913
    persisted: Mapping[str, Any],
    *,
    key: tuple[str, str, str, str],
    spec: QuotaWindowSpec | None,
    default_tz: str,
    current: datetime,
    local_tz: tzinfo | None,
) -> dict[str, Any]:
    used = int(persisted.get("used_value") or 0)
    eff_limit = persisted.get("limit_value")
    if eff_limit is None and spec is not None:
        eff_limit = spec.limit
    reset_dt = parse_iso_utc(persisted.get("reset_at_utc"))
    blocked_dt = parse_iso_utc(persisted.get("blocked_until_utc"))
    if reset_dt is not None and current >= reset_dt:
        used, reset_dt = 0, None
    if blocked_dt is not None and current >= blocked_dt:
        blocked_dt = None
    fallback = (
        next_window_reset_utc(
            spec.reset_policy,
            now=current,
            window_seconds=spec.window_seconds,
            tz_name=spec.timezone or default_tz,
        )
        if spec is not None
        else None
    )
    display_reset = blocked_dt or reset_dt or fallback
    eff_row = {**persisted, "used_value": used, "blocked_until_utc": to_iso_utc(blocked_dt)}
    return {
        "provider": key[0],
        "scope_type": key[1],
        "scope_key": key[2],
        "window_name": key[3],
        "used_value": used,
        "limit_value": eff_limit,
        "reset_at_utc": to_iso_utc(display_reset),
        "reset_countdown_local": format_reset_countdown_local(
            display_reset, now=current, local_tz=local_tz
        ),
        "source": str(persisted.get("source") or "catalog_seed"),
        "status": _window_status(eff_row, eff_limit, current),
    }


def _row_from_spec(  # noqa: PLR0913
    engine: UnifiedQuotaEngine,
    *,
    key: tuple[str, str, str, str],
    spec: QuotaWindowSpec,
    default_tz: str,
    current: datetime,
    local_tz: tzinfo | None,
) -> dict[str, Any]:
    persisted = engine.store.get_window(*key) or {}
    return _build_display_row(
        persisted, key=key, spec=spec, default_tz=default_tz, current=current, local_tz=local_tz
    )


def _append_account_rows(
    engine: UnifiedQuotaEngine,
    rows: list[dict[str, Any]],
    seen: set[tuple[str, str, str, str]],
    *,
    current: datetime,
    local_tz: tzinfo | None,
) -> None:
    for p in engine.catalog.list_providers():
        for spec in p.account_windows:
            key = (p.provider_id, "account", p.provider_id, spec.window_name)
            seen.add(key)
            row = _row_from_spec(
                engine,
                key=key,
                spec=spec,
                default_tz=p.reset_timezone,
                current=current,
                local_tz=local_tz,
            )
            rows.append(row)


def _append_model_rows(  # noqa: PLR0913
    engine: UnifiedQuotaEngine,
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    rows: list[dict[str, Any]],
    seen: set[tuple[str, str, str, str]],
    *,
    current: datetime,
    local_tz: tzinfo | None,
) -> None:
    raw = (
        models_catalog.get("models", []) if isinstance(models_catalog, Mapping) else models_catalog
    )
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return
    for entry in raw:
        if not isinstance(entry, Mapping) or str(entry.get("status") or "") == "paused":
            continue
        sid = str(entry.get("model_id") or "").strip()
        ep = str(entry.get("endpoint_url") or "").strip() or None
        prov = canonical_provider_key(
            str(entry.get("provider") or ""), slot_id=sid, endpoint_url=ep
        )
        quota = engine.catalog.resolve(prov, str(entry.get("upstream_model") or ""))
        for spec in quota.model_windows:
            key = (quota.provider_id, "model", quota.upstream_model, spec.window_name)
            if key not in seen:
                seen.add(key)
                row = _row_from_spec(
                    engine,
                    key=key,
                    spec=spec,
                    default_tz=quota.reset_timezone,
                    current=current,
                    local_tz=local_tz,
                )
                rows.append(row)


def _extra_row_spec(
    engine: UnifiedQuotaEngine, provider: str, scope_type: str, scope_key: str, window_name: str
) -> tuple[QuotaWindowSpec | None, str]:
    quota = engine.catalog.resolve(provider, None if scope_type == "account" else scope_key)
    windows = quota.account_windows if scope_type == "account" else quota.model_windows
    return next((w for w in windows if w.window_name == window_name), None), quota.reset_timezone


def _append_extra_persisted_rows(
    engine: UnifiedQuotaEngine,
    rows: list[dict[str, Any]],
    seen: set[tuple[str, str, str, str]],
    *,
    current: datetime,
    local_tz: tzinfo | None,
) -> None:
    for p in engine.store.list_windows():
        key = (str(p["provider"]), str(p["scope_type"]), str(p["scope_key"]), str(p["window_name"]))
        if key in seen:
            continue
        seen.add(key)
        spec, default_tz = _extra_row_spec(engine, *key)
        rows.append(
            _build_display_row(
                p, key=key, spec=spec, default_tz=default_tz, current=current, local_tz=local_tz
            )
        )


def _billing_gated_summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    parked = [r for r in rows if r.get("status") == "tier_unavailable"]
    counts = Counter(str(r.get("provider") or "unknown") for r in parked)
    return {"count": len(parked), "by_provider": dict(sorted(counts.items()))}


def build_quota_report_payload(
    engine: UnifiedQuotaEngine,
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    *,
    now: datetime | float | int | None = None,
    local_tz: tzinfo | None = None,
) -> dict[str, Any]:
    """Build a redacted quota visibility payload for ``doctor --quota``."""
    current = engine.now(now)
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str]] = set()
    _append_account_rows(engine, rows, seen, current=current, local_tz=local_tz)
    _append_model_rows(engine, models_catalog, rows, seen, current=current, local_tz=local_tz)
    _append_extra_persisted_rows(engine, rows, seen, current=current, local_tz=local_tz)
    rows.sort(key=lambda r: (r["provider"], r["scope_type"], r["scope_key"], r["window_name"]))
    payload = {
        "generated_at_utc": to_iso_utc(current),
        "row_count": len(rows),
        "billing_gated": _billing_gated_summary(rows),
        "rows": rows,
        "catalogs_mutated": False,
    }
    return dict(redact_payload_values(payload, redact_pii=True))


def _format_quota_row(row: Mapping[str, Any]) -> str:
    scope_label = (
        f"{row.get('scope_key')} ({row.get('scope_type')})"
        if row.get("scope_type") == "account"
        else str(row.get("scope_key") or "-")
    )
    lim = row.get("limit_value")
    usage = f"{row.get('used_value', 0)}/{'Unlimited' if lim is None else lim}"
    return (
        f"{row.get('provider')} | {scope_label} | {row.get('window_name')} | "
        f"{usage} | {row.get('reset_countdown_local', '-')} | "
        f"{row.get('source', 'catalog_seed')} | {row.get('status', 'open')}"
    )


def _partition_quota_rows(
    rows: Sequence[Mapping[str, Any]], *, show_billing_gated: bool
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    parked = [r for r in rows if r.get("status") == "tier_unavailable"]
    if show_billing_gated:
        return list(rows), parked
    p_models = {
        (str(r.get("provider") or ""), str(r.get("scope_key") or ""))
        for r in parked
        if r.get("scope_type") == "model"
    }
    p_accts = {str(r.get("provider") or "") for r in parked if r.get("scope_type") == "account"}
    visible = [
        r
        for r in rows
        if r.get("status") != "tier_unavailable"
        and str(r.get("provider") or "") not in p_accts
        and (str(r.get("provider") or ""), str(r.get("scope_key") or "")) not in p_models
    ]
    return visible, parked


def _format_billing_gated_summary(
    parked: Sequence[Mapping[str, Any]], *, show_billing_gated: bool
) -> str | None:
    if not parked:
        return None
    counts = Counter(str(r.get("provider") or "unknown") for r in parked)
    breakdown = ", ".join(f"{p}={c}" for p, c in sorted(counts.items()))
    summary = f"Billing-gated (tier_unavailable): {len(parked)} parked ({breakdown})"
    return summary if show_billing_gated else f"{summary} — pass --show-billing-gated for details"


def format_quota_table(payload: Mapping[str, Any], *, show_billing_gated: bool = False) -> str:
    """Format redacted quota rows into a compact table, collapsing ``tier_unavailable`` rows."""
    redacted = dict(redact_payload_values(dict(payload), redact_pii=True))
    raw_rows = redacted.get("rows")
    rows: list[Mapping[str, Any]] = (
        [r for r in raw_rows if isinstance(r, Mapping)] if isinstance(raw_rows, list) else []
    )
    visible, parked = _partition_quota_rows(rows, show_billing_gated=show_billing_gated)
    header = "Provider | Model/Scope | Window | Used/Limit | Reset (Local) | Source | Status"
    lines = ["=== Unified Quota Engine Status ===", header, "-" * len(header)]
    if visible:
        lines.extend(_format_quota_row(r) for r in visible)
    elif not parked:
        lines.append("(no active quota windows recorded)")
    if footer := _format_billing_gated_summary(parked, show_billing_gated=show_billing_gated):
        lines.append(footer)
    return "\n".join(lines)


def _provider_probe_secret(
    pid: str, models_catalog: Any, report: Mapping[str, Any], preferred: str | None
) -> tuple[str | None, str | None]:
    raw = (
        models_catalog.get("models", [])
        if isinstance(models_catalog, Mapping)
        else (models_catalog or [])
    )
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return None, preferred
    diags = report.get("slot_diagnostics")
    diag_bk = {
        str(d.get("model_id") or "").strip(): str(d.get("resolved_secret_backend") or "").strip()
        for d in (
            diags if isinstance(diags, Sequence) and not isinstance(diags, str | bytes) else ()
        )
        if isinstance(d, Mapping) and str(d.get("resolved_secret_backend") or "").strip()
    }
    for entry in raw:
        if not isinstance(entry, Mapping) or str(entry.get("status") or "") == "paused":
            continue
        if resolve_slot_provider_and_model(entry, None)[0] == pid and (
            sref := str(entry.get("secret_ref") or "").strip()
        ):
            return sref, preferred or diag_bk.get(str(entry.get("model_id") or "").strip())
    return None, preferred


def attach_quota_doctor_report(  # noqa: PLR0913
    report: dict[str, Any],
    models_catalog: Mapping[str, Any] | None = None,
    *,
    engine: Any | None = None,
    now: datetime | float | int | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    secret_resolver: Any = None,
    preferred_secret_backend: str | None = None,
    http_transport: Any = None,
    run_live_probes: bool | None = None,
    no_prompt: bool = False,
) -> dict[str, Any]:
    """Attach a read-only ``quota_engine`` visibility table (with live zero-token probes)."""
    import sys  # noqa: PLC0415

    from adapters.quota_engine.compat_bridge import shared_quota_engine  # noqa: PLC0415

    del no_prompt
    active = engine or shared_quota_engine()
    do_probe = (
        run_live_probes
        if run_live_probes is not None
        else (
            http_transport is not None
            or ("unittest" not in sys.modules and not report.get("offline_mode"))
        )
    )
    live_probes: list[dict[str, Any]] = []
    if do_probe:
        for spec in active.catalog.list_providers():
            if spec.status != "active" or spec.live_status_probe is None:
                continue
            sref, bk = _provider_probe_secret(
                spec.provider_id, models_catalog, report, preferred_secret_backend
            )
            try:
                res = probe_provider_live_quota(
                    spec,
                    store=active.store,
                    secret_ref=sref,
                    secret_resolver=secret_resolver,
                    preferred_secret_backend=bk,
                    secrets_catalog=secrets_catalog,
                    http_transport=http_transport,
                    now=now,
                )
            except Exception as exc:  # noqa: BLE001
                res = {"provider": spec.provider_id, "status": "error", "detail": str(exc)[:160]}
            live_probes.append(dict(redact_payload_values(res, redact_pii=True)))
    payload = build_quota_report_payload(active, models_catalog=models_catalog, now=now)
    payload["live_probes"] = live_probes
    report["quota_engine"], report["catalogs_mutated"] = payload, False
    return report


__all__ = [
    "attach_quota_doctor_report",
    "build_quota_report_payload",
    "format_drain_plan",
    "format_morning_brief_markdown",
    "format_quota_table",
    "write_morning_brief_file",
]
