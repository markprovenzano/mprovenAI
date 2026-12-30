"""Redacted table and Morning Brief Markdown formatters for doctor --quota and drain."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any

from adapters.model_check_parts.model_lineage import canonical_provider_key
from adapters.quota_engine.catalog import QuotaWindowSpec
from adapters.quota_engine.clock_resets import (
    format_reset_countdown_local,
    next_window_reset_utc,
    parse_iso_utc,
    to_iso_utc,
)
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_engine.probes import attach_quota_doctor_report
from mprovenAI.harness.runtime_policy import redact_payload_values


def _as_map(raw: Any) -> Mapping[str, Any]:
    return raw if isinstance(raw, Mapping) else {}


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


def _row_from_spec(  # noqa: PLR0913
    engine: UnifiedQuotaEngine,
    *,
    provider: str,
    scope_type: str,
    scope_key: str,
    spec: QuotaWindowSpec,
    default_tz: str,
    current: datetime,
    local_tz: tzinfo | None,
) -> dict[str, Any]:
    persisted = engine.store.get_window(provider, scope_type, scope_key, spec.window_name) or {}
    used = int(persisted.get("used_value") or 0)
    eff_limit = persisted.get("limit_value")
    if eff_limit is None:
        eff_limit = spec.limit
    reset_dt = parse_iso_utc(persisted.get("reset_at_utc"))
    blocked_dt = parse_iso_utc(persisted.get("blocked_until_utc"))
    if reset_dt is not None and current >= reset_dt:
        used, reset_dt = 0, None
    if blocked_dt is not None and current >= blocked_dt:
        blocked_dt = None
    display_reset = (
        blocked_dt
        or reset_dt
        or next_window_reset_utc(
            spec.reset_policy,
            now=current,
            window_seconds=spec.window_seconds,
            tz_name=spec.timezone or default_tz,
        )
    )
    eff_row = {**persisted, "used_value": used, "blocked_until_utc": to_iso_utc(blocked_dt)}
    return {
        "provider": provider,
        "scope_type": scope_type,
        "scope_key": scope_key,
        "window_name": spec.window_name,
        "used_value": used,
        "limit_value": eff_limit,
        "reset_at_utc": to_iso_utc(display_reset),
        "reset_countdown_local": format_reset_countdown_local(
            display_reset, now=current, local_tz=local_tz
        ),
        "source": str(persisted.get("source") or "catalog_seed"),
        "status": _window_status(eff_row, eff_limit, current),
    }


def _append_account_rows(
    engine: UnifiedQuotaEngine,
    rows: list[dict[str, Any]],
    seen: set[tuple[str, str, str, str]],
    *,
    current: datetime,
    local_tz: tzinfo | None,
) -> None:
    for pspec in engine.catalog.list_providers():
        for spec in pspec.account_windows:
            seen.add((pspec.provider_id, "account", pspec.provider_id, spec.window_name))
            rows.append(
                _row_from_spec(
                    engine,
                    provider=pspec.provider_id,
                    scope_type="account",
                    scope_key=pspec.provider_id,
                    spec=spec,
                    default_tz=pspec.reset_timezone,
                    current=current,
                    local_tz=local_tz,
                )
            )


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
        models_catalog.get("models", [])
        if isinstance(models_catalog, Mapping)
        else (models_catalog or [])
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
            if key in seen:
                continue
            seen.add(key)
            rows.append(
                _row_from_spec(
                    engine,
                    provider=quota.provider_id,
                    scope_type="model",
                    scope_key=quota.upstream_model,
                    spec=spec,
                    default_tz=quota.reset_timezone,
                    current=current,
                    local_tz=local_tz,
                )
            )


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
        rdt = parse_iso_utc(p.get("blocked_until_utc")) or parse_iso_utc(p.get("reset_at_utc"))
        rows.append(
            {
                "provider": key[0],
                "scope_type": key[1],
                "scope_key": key[2],
                "window_name": key[3],
                "used_value": int(p.get("used_value") or 0),
                "limit_value": p.get("limit_value"),
                "reset_at_utc": to_iso_utc(rdt),
                "reset_countdown_local": format_reset_countdown_local(
                    rdt, now=current, local_tz=local_tz
                ),
                "source": str(p.get("source") or "catalog_seed"),
                "status": _window_status(p, p.get("limit_value"), current),
            }
        )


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
    return dict(
        redact_payload_values(
            {
                "generated_at_utc": to_iso_utc(current),
                "row_count": len(rows),
                "rows": rows,
                "catalogs_mutated": False,
            },
            redact_pii=True,
        )
    )


def format_quota_table(payload: Mapping[str, Any]) -> str:
    """Format redacted quota rows into a compact aligned plain-text table."""
    redacted = dict(redact_payload_values(dict(payload), redact_pii=True))
    rows = redacted.get("rows") if isinstance(redacted.get("rows"), list) else []
    header = "Provider | Model/Scope | Window | Used/Limit | Reset (Local) | Source | Status"
    lines = ["=== Unified Quota Engine Status ===", header, "-" * len(header)]
    if not rows:
        lines.append("(no active quota windows recorded)")
        return "\n".join(lines)
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        scope_label = (
            f"{row.get('scope_key')} ({row.get('scope_type')})"
            if row.get("scope_type") == "account"
            else str(row.get("scope_key") or "-")
        )
        lim = row.get("limit_value")
        usage = f"{row.get('used_value', 0)}/{'Unlimited' if lim is None else lim}"
        lines.append(
            f"{row.get('provider')} | {scope_label} | {row.get('window_name')} | "
            f"{usage} | {row.get('reset_countdown_local', '-')} | "
            f"{row.get('source', 'catalog_seed')} | {row.get('status', 'open')}"
        )
    return "\n".join(lines)


def format_drain_plan(summary: Mapping[str, Any]) -> str:
    """Render a concise redacted summary for ``drain --dry-run`` or completed drain runs."""
    redacted = dict(redact_payload_values(dict(summary), redact_pii=True))
    plan = _as_map(redacted.get("budget_plan"))
    eff_stop = plan.get("effective_stop_utc")
    wake_m = plan.get("wake_buffer_minutes")
    max_usd = float(plan.get("max_cost_usd") or 0.0)
    lines = [
        "=== Offline / Sleep Window Drain Plan ===",
        f"Session: {redacted.get('session_id', 'preview')} | Mode: {redacted.get('mode', 'mixed')} "
        f"| Status: {redacted.get('status', 'dry_run')}",
        f"Window: {redacted.get('started_at_utc')} -> {redacted.get('ends_at_utc')} "
        f"(effective cutoff: {eff_stop}, wake buffer: {wake_m}m)",
        f"Budget guard: max_cost_usd=${max_usd:.2f} | "
        f"use_post_reset_budget={bool(redacted.get('use_post_reset_budget'))} | "
        f"interactive_reserve=0% (active)",
        f"Expiring-first cloud wave: {len(plan.get('expiring_first_wave') or [])} model(s) | "
        f"Standard cloud wave: {len(plan.get('standard_cloud_wave') or [])} model(s) | "
        f"Continuous local lanes: {len(plan.get('local_lanes') or [])}",
    ]
    for label, key in (
        ("Wave 1 (expiring before wake)", "expiring_first_wave"),
        ("Wave 2 (remaining window)", "standard_cloud_wave"),
    ):
        wave = plan.get(key)
        if isinstance(wave, list) and wave:
            lines.append(f"{label}:")
            lines.extend(
                f"  - {i.get('provider')} | {i.get('upstream_model')} | "
                f"rem={i.get('remaining_requests')}/{i.get('limit_requests')} | "
                f"reset={i.get('reset_countdown_local')} | lane={i.get('lane_key')}"
                for i in wave
                if isinstance(i, Mapping)
            )
    if report_path := redacted.get("morning_brief_path"):
        lines.append(f"Morning Brief: {report_path}")
    lines.append(f"Catalogs mutated: {bool(redacted.get('catalogs_mutated'))}")
    return "\n".join(lines)


def format_morning_brief_markdown(summary: Mapping[str, Any]) -> str:
    """Render a redacted Morning Brief Markdown report for ``ledger/drain_reports/``."""
    redacted = dict(redact_payload_values(dict(summary), redact_pii=True))
    plan = _as_map(redacted.get("budget_plan"))
    metrics = _as_map(redacted.get("metrics"))
    win_start, win_end = redacted.get("started_at_utc"), redacted.get("ends_at_utc")
    restored = bool(metrics.get("interactive_reserve_restored", True))
    skipped = int(metrics.get("post_reset_skipped") or 0)
    cost = float(metrics.get("estimated_cost_usd") or 0.0)
    lines = [
        f"# Morning Brief — Drain Session `{redacted.get('session_id', 'session')}`",
        "",
        f"- **Status**: `{redacted.get('status', 'completed')}`",
        f"- **Mode**: `{redacted.get('mode', 'mixed')}`",
        f"- **Window (UTC)**: `{win_start}` to `{win_end}`",
        f"- **Effective Wake-Buffer Cutoff (UTC)**: `{plan.get('effective_stop_utc')}`",
        f"- **Post-Reset Budget Used**: `{bool(redacted.get('use_post_reset_budget'))}`",
        f"- **Interactive Reserve Restored**: `{restored}`",
        f"- **Jobs Completed**: `{int(metrics.get('jobs_completed') or 0)}`",
        f"- **Jobs Skipped (Post-Reset Protected)**: `{skipped}`",
        f"- **Estimated Cost (USD)**: `${cost:.4f}`",
        f"- **Catalogs Mutated**: `{bool(redacted.get('catalogs_mutated'))}`",
        "",
        "## Planned Cloud Waves",
        "",
        "| Wave | Provider | Model | Remaining/Limit | Reset (Local) | Lane |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for lbl, k in (("expiring_first", "expiring_first_wave"), ("standard", "standard_cloud_wave")):
        lines.extend(
            f"| {lbl} | {i.get('provider')} | {i.get('upstream_model')} | "
            f"{i.get('remaining_requests')}/{i.get('limit_requests')} | "
            f"{i.get('reset_countdown_local')} | {i.get('lane_key')} |"
            for i in (plan.get(k) or [])
            if isinstance(i, Mapping)
        )
    lines.append("")
    return "\n".join(lines)


def write_morning_brief_file(
    session: Mapping[str, Any], *, reports_dir: Path, catalogs_dir: Path | None = None
) -> str:
    """Write a redacted Morning Brief Markdown file strictly outside ``catalogs/``."""
    resolved = reports_dir.resolve()
    protected = (catalogs_dir or Path("catalogs")).resolve()
    if resolved == protected or protected in resolved.parents:
        raise ValueError("drain reports directory must remain outside catalogs/")
    resolved.mkdir(parents=True, exist_ok=True)
    md_file = resolved / f"{session.get('session_id', 'session')}.md"
    md_file.write_text(
        format_morning_brief_markdown({**session, "catalogs_mutated": False}), encoding="utf-8"
    )
    return str(md_file)


__all__ = [
    "attach_quota_doctor_report",
    "build_quota_report_payload",
    "format_drain_plan",
    "format_morning_brief_markdown",
    "format_quota_table",
    "write_morning_brief_file",
]
