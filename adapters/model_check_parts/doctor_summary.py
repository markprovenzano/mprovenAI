"""Concise plain-English rendering for ``--doctor`` summaries."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from adapters.onboarding_parts.provider_discovery import format_provider_discovery_line
from mprovenAI.harness.runtime_policy import redact_payload_values

_STANDBY_REASONS = frozenset({"cold_start_reserve", "legacy_alias"})


def _clean_str_items(raw: Any) -> list[str]:
    """Extract trimmed non-blank strings from sequence ``raw`` preserving order."""
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def _diag_index(slot_diagnostics: Any) -> dict[str, Mapping[str, Any]]:
    """Index ``slot_diagnostics`` mappings by ``model_id``."""
    if not isinstance(slot_diagnostics, Sequence) or isinstance(slot_diagnostics, str | bytes):
        return {}
    indexed: dict[str, Mapping[str, Any]] = {}
    for item in slot_diagnostics:
        if isinstance(item, Mapping):
            mid = str(item.get("model_id") or "").strip()
            if mid:
                indexed[mid] = item
    return indexed


def _slot_label(model_id: str, diag: Mapping[str, Any] | None) -> str:
    """Format ``model_id (upstream_model)`` when an upstream model is present."""
    upstream = str((diag or {}).get("upstream_model") or "").strip()
    if upstream and upstream != model_id:
        return f"{model_id} ({upstream})"
    return model_id


def _format_slot_list(slot_ids: Sequence[str], by_id: Mapping[str, Mapping[str, Any]]) -> str:
    """Format a comma-separated list of slots with optional upstream model labels."""
    if not slot_ids:
        return "none"
    return ", ".join(_slot_label(mid, by_id.get(mid)) for mid in slot_ids)


def _format_attention_slots(slot_diagnostics: Any) -> list[str]:
    """Collect active slots needing intervention, skipping paused, templates, and reserves."""
    if not isinstance(slot_diagnostics, Sequence) or isinstance(slot_diagnostics, str | bytes):
        return []
    flagged: list[str] = []
    for item in slot_diagnostics:
        if not isinstance(item, Mapping):
            continue
        model_id = str(item.get("model_id", "")).strip()
        reason = str(item.get("reason", "")).strip()
        status_reason = str(item.get("status_reason") or "").strip()
        if not model_id or item.get("health_status") == "healthy":
            continue
        if bool(item.get("paused")) or reason in {"endpoint unconfigured", "paused"}:
            continue
        if status_reason in _STANDBY_REASONS and reason.startswith("local offline"):
            continue
        label = _slot_label(model_id, item)
        flagged.append(f"{label} ({reason})" if reason else label)
    return flagged


def _observed_paused_error(
    mid: str, src: Mapping[str, Any], outcomes_map: Mapping[str, Any]
) -> tuple[int | None, str | None]:
    fb_row = outcomes_map.get(mid)
    row = fb_row if isinstance(fb_row, Mapping) else {}
    raw_code = src.get("last_http_status", row.get("last_http_status", row.get("status_code")))
    code = int(raw_code) if isinstance(raw_code, int) and not isinstance(raw_code, bool) else None
    raw_err = (
        src.get("last_error_reason")
        or row.get("last_error_reason")
        or row.get("failure_reason")
        or row.get("quarantine_reason")
    )
    err = str(raw_err).strip() if isinstance(raw_err, str) and raw_err.strip() else None
    return code, err


def _paused_entries(
    redacted: Mapping[str, Any],
    by_id: Mapping[str, Mapping[str, Any]],
    routing_feedback: Mapping[str, Any] | None = None,
) -> list[tuple[str, str, str, int | None, str | None]]:
    """Collect paused-slot metadata plus any recorded HTTP status or error reason."""
    fb = (
        routing_feedback
        if isinstance(routing_feedback, Mapping)
        else redacted.get("routing_feedback")
    )
    outcomes = fb.get("slot_outcomes") if isinstance(fb, Mapping) else None
    outcomes_map = outcomes if isinstance(outcomes, Mapping) else {}
    raw_details = redacted.get("paused_slot_details")
    if isinstance(raw_details, Sequence) and not isinstance(raw_details, str | bytes):
        entries = [
            (
                mid,
                str(d.get("upstream_model") or "").strip(),
                str(d.get("status_reason") or d.get("reason") or "paused").strip(),
                *_observed_paused_error(mid, d, outcomes_map),
            )
            for d in raw_details
            if isinstance(d, Mapping) and (mid := str(d.get("model_id") or "").strip())
        ]
        if entries:
            return entries
    return [
        (
            mid,
            str((diag := by_id.get(mid) or {}).get("upstream_model") or "").strip(),
            str(diag.get("status_reason") or diag.get("reason") or "paused").strip(),
            *_observed_paused_error(mid, diag, outcomes_map),
        )
        for mid in _clean_str_items(redacted.get("paused_slots"))
    ]


def _format_observed_error(code: int | None, err: str | None) -> str:
    if code is not None and err:
        if f"HTTP {code}" in err or f"http_{code}" in err.lower():
            return err
        return f"HTTP {code} ({err})"
    if code is not None:
        return f"HTTP {code}"
    return err or ""


def _format_paused_lines(
    redacted: Mapping[str, Any],
    by_id: Mapping[str, Mapping[str, Any]],
    *,
    show_paused: bool,
    routing_feedback: Mapping[str, Any] | None = None,
) -> list[str]:
    """Render collapsed paused-slot count + reason summary, or expanded details."""
    entries = _paused_entries(redacted, by_id, routing_feedback)
    if not entries:
        return ["Paused slots: none"]
    counts = Counter(reason for _mid, _up, reason, _code, _err in entries)
    breakdown = ", ".join(f"{reason}: {counts[reason]}" for reason in sorted(counts))
    header = f"Paused slots: {len(entries)} ({breakdown})"
    if not show_paused:
        return [f"{header} — pass --show-paused for details"]
    lines = [header]
    for mid, upstream, reason, code, err in entries:
        label = f"{mid} ({upstream})" if upstream and upstream != mid else mid
        observed = _format_observed_error(code, err)
        detail = f"{reason}; last observed: {observed}" if observed else reason
        lines.append(f"  - {label} [{detail}]")
    return lines


def _mapping_entries(raw: Any) -> list[Mapping[str, Any]]:
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [item for item in raw if isinstance(item, Mapping)]


def _format_watchlist_entry(entry: Mapping[str, Any]) -> str:
    prov = str(entry.get("provider") or "provider")
    up = str(entry.get("upstream_model") or "model")
    probes = int(entry.get("consecutive_outage_probes") or 1)
    when = "due now" if entry.get("due_for_probe") else str(entry.get("next_probe_at_utc") or "")
    err = str(entry.get("last_error_reason") or entry.get("failure_reason") or "outage")
    return f"  - {prov}|{up} [probes={probes}, next={when}, reason={err}]"


def _format_watchlist_lines(redacted: Mapping[str, Any], *, show_watchlist: bool) -> list[str]:
    """Render concise outage watchlist count or expanded ``temporarily_unavailable`` entries."""
    wl = redacted.get("model_watchlist")
    if not isinstance(wl, Mapping):
        return []
    entries = _mapping_entries(wl.get("entries"))
    count = int(wl.get("count") or len(entries))
    if count <= 0:
        return ["Outage watchlist: none"] if show_watchlist else []
    due = int(wl.get("due_count") or sum(1 for e in entries if e.get("due_for_probe")))
    header = f"Outage watchlist: {count} temporarily_unavailable ({due} due for re-probe)"
    if not show_watchlist:
        return [f"{header} — pass --show-watchlist for details"]
    return [header, *(_format_watchlist_entry(e) for e in entries)]


def _format_deferred_entry(entry: Mapping[str, Any]) -> str:
    prov = str(entry.get("provider") or "provider")
    up = str(entry.get("upstream_model") or "model")
    mod = str(entry.get("modality") or "non_chat")
    harness = str(entry.get("required_harness") or f"{mod}_eval")
    return f"  - {prov}|{up} [modality={mod}, required_harness={harness}]"


def _format_deferred_lines(redacted: Mapping[str, Any], *, show_deferred: bool) -> list[str]:
    """Render concise deferred-modality holding pen counts or expanded modality breakdown."""
    deferred = redacted.get("deferred_modality_models")
    if not isinstance(deferred, Mapping):
        return []
    entries = _mapping_entries(deferred.get("entries"))
    count = int(deferred.get("count") or len(entries))
    if count <= 0:
        return ["Deferred modalities: none"] if show_deferred else []
    by_mod = deferred.get("by_modality")
    breakdown = (
        ", ".join(f"{m}={c}" for m, c in sorted(by_mod.items()))
        if isinstance(by_mod, Mapping) and by_mod
        else f"total={count}"
    )
    header = f"Deferred modalities: {count} parked ({breakdown})"
    if not show_deferred:
        return [f"{header} — pass --show-deferred for details"]
    return [header, *(_format_deferred_entry(e) for e in entries)]


def _format_watchlist_probe_lines(redacted: Mapping[str, Any]) -> list[str]:
    probes = redacted.get("watchlist_probes")
    if not isinstance(probes, Mapping):
        return []
    probed = int(probes.get("probed_count") or 0)
    grads = _mapping_entries(probes.get("graduated"))
    still = _mapping_entries(probes.get("still_unavailable"))
    skipped = _mapping_entries(probes.get("skipped"))
    if probed == 0 and not skipped:
        return []
    grad_names = ", ".join(f"{g.get('provider')}|{g.get('upstream_model')}" for g in grads[:4])
    suffix = f" [graduated: {grad_names}]" if grad_names else ""
    return [
        f"Watchlist recovery probes: {probed} probed, {len(grads)} graduated, "
        f"{len(still)} still unavailable, {len(skipped)} skipped{suffix}"
    ]


def _append_optional_views(
    lines: list[str],
    redacted: Mapping[str, Any],
    *,
    show_compute_cloud: bool,
    show_quota: bool,
    show_billing_gated: bool = False,
) -> None:
    if isinstance(unlock := redacted.get("billing_unlock"), Mapping):
        prov = str(unlock.get("provider") or "provider")
        cleared = int(unlock.get("cleared_rows") or 0)
        lines.append(f"Billing unlock ({prov}): cleared {cleared} tier_unavailable row(s)")
    if show_compute_cloud:
        from adapters.quota_parts.compute_cloud import format_compute_cloud_bench  # noqa: PLC0415

        if isinstance(bench := redacted.get("compute_cloud_bench"), Mapping):
            lines.append(format_compute_cloud_bench(bench))
    if show_quota:
        from adapters.quota_engine.report import format_quota_table  # noqa: PLC0415

        if isinstance(qpayload := redacted.get("quota_engine"), Mapping):
            lines.append(format_quota_table(qpayload, show_billing_gated=show_billing_gated))
    if (show_compute_cloud or show_quota) and not any("Catalogs mutated:" in ln for ln in lines):
        lines.append("Catalogs mutated: False")


def _append_doctor_extras(  # noqa: PLR0913
    lines: list[str],
    redacted: Mapping[str, Any],
    *,
    show_discovered: bool,
    show_compute_cloud: bool,
    show_quota: bool,
    show_billing_gated: bool = False,
) -> None:
    if disc_line := format_provider_discovery_line(
        redacted.get("provider_model_discovery"), show_discovered=show_discovered
    ):
        lines.append(disc_line)
    if ctx_advisory := str(redacted.get("ollama_context_advisory") or "").strip():
        lines.append(ctx_advisory)
    if next_steps := _clean_str_items(redacted.get("next_steps")):
        lines.append(f"Next steps: {next_steps[0]}")
    if saved := str(redacted.get("saved_output_path") or "").strip():
        lines.append(f"Saved report: {saved}")
    _append_optional_views(
        lines,
        redacted,
        show_compute_cloud=show_compute_cloud,
        show_quota=show_quota,
        show_billing_gated=show_billing_gated,
    )


def format_doctor_summary(  # noqa: PLR0913
    report: Mapping[str, Any],
    *,
    show_paused: bool = False,
    show_watchlist: bool = False,
    show_deferred: bool = False,
    show_discovered: bool = False,
    show_compute_cloud: bool = False,
    show_quota: bool = False,
    show_billing_gated: bool = False,
    routing_feedback: Mapping[str, Any] | None = None,
) -> str:
    """Render a concise, secret/PII-redacted plain-English ``--doctor`` summary card."""
    redacted = dict(redact_payload_values(report, redact_pii=True))
    by_id = _diag_index(redacted.get("slot_diagnostics"))
    discovered = _clean_str_items(redacted.get("discovered_local_models"))
    attention = _format_attention_slots(redacted.get("slot_diagnostics"))
    ready_local = _format_slot_list(_clean_str_items(redacted.get("ready_local_slots")), by_id)
    ready_cloud = _format_slot_list(_clean_str_items(redacted.get("ready_cloud_slots")), by_id)
    lines = [
        "=== mprovenAI Runtime Doctor Summary ===",
        f"Status: {str(redacted.get('status', 'unknown'))}",
        f"Default secret backend: {str(redacted.get('default_secret_backend') or 'none')}",
        f"Ready local slots: {ready_local}",
        f"Discovered local models: {', '.join(discovered) if discovered else 'none'}",
        f"Ready cloud slots: {ready_cloud}",
        *_format_paused_lines(
            redacted, by_id, show_paused=show_paused, routing_feedback=routing_feedback
        ),
        *_format_watchlist_lines(redacted, show_watchlist=show_watchlist),
        *_format_watchlist_probe_lines(redacted),
        *_format_deferred_lines(redacted, show_deferred=show_deferred),
        f"Slots needing attention: {', '.join(attention) if attention else 'none'}",
    ]
    _append_doctor_extras(
        lines,
        redacted,
        show_discovered=show_discovered,
        show_compute_cloud=show_compute_cloud,
        show_quota=show_quota,
        show_billing_gated=show_billing_gated,
    )
    lines.append("Run with --json for full redacted diagnostics and usage_snapshot.")
    return "\n".join(lines)


__all__ = ["format_doctor_summary"]
