"""Concise plain-English rendering for ``--doctor`` summaries."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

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


def _paused_entries(
    redacted: Mapping[str, Any], by_id: Mapping[str, Mapping[str, Any]]
) -> list[tuple[str, str, str]]:
    """Collect ``(model_id, upstream_model, reason)`` tuples for all paused slots."""
    raw_details = redacted.get("paused_slot_details")
    if isinstance(raw_details, Sequence) and not isinstance(raw_details, str | bytes):
        entries = [
            (
                str(d.get("model_id") or "").strip(),
                str(d.get("upstream_model") or "").strip(),
                str(d.get("status_reason") or d.get("reason") or "paused").strip(),
            )
            for d in raw_details
            if isinstance(d, Mapping) and str(d.get("model_id") or "").strip()
        ]
        if entries:
            return entries
    paused_ids = _clean_str_items(redacted.get("paused_slots"))
    return [
        (
            mid,
            str((by_id.get(mid) or {}).get("upstream_model") or "").strip(),
            str(
                (by_id.get(mid) or {}).get("status_reason")
                or (by_id.get(mid) or {}).get("reason")
                or "paused"
            ).strip(),
        )
        for mid in paused_ids
    ]


def _format_paused_lines(
    redacted: Mapping[str, Any], by_id: Mapping[str, Mapping[str, Any]], *, show_paused: bool
) -> list[str]:
    """Render collapsed paused-slot count + reason summary, or expanded details."""
    entries = _paused_entries(redacted, by_id)
    if not entries:
        return ["Paused slots: none"]
    counts = Counter(reason for _mid, _up, reason in entries)
    breakdown = ", ".join(f"{reason}: {counts[reason]}" for reason in sorted(counts))
    header = f"Paused slots: {len(entries)} ({breakdown})"
    if not show_paused:
        return [f"{header} — pass --show-paused for details"]
    lines = [header]
    for mid, upstream, reason in entries:
        label = f"{mid} ({upstream})" if upstream and upstream != mid else mid
        lines.append(f"  - {label} [{reason}]")
    return lines


def format_doctor_summary(report: Mapping[str, Any], *, show_paused: bool = False) -> str:
    """Render a concise, secret/PII-redacted plain-English ``--doctor`` summary card."""
    redacted = dict(redact_payload_values(report, redact_pii=True))
    by_id = _diag_index(redacted.get("slot_diagnostics"))
    status = str(redacted.get("status", "unknown"))
    backend = str(redacted.get("default_secret_backend") or "none")
    ready_local = _clean_str_items(redacted.get("ready_local_slots"))
    discovered = _clean_str_items(redacted.get("discovered_local_models"))
    ready_cloud = _clean_str_items(redacted.get("ready_cloud_slots"))
    attention = _format_attention_slots(redacted.get("slot_diagnostics"))
    next_steps = _clean_str_items(redacted.get("next_steps"))
    lines = [
        "=== mprovenAI Runtime Doctor Summary ===",
        f"Status: {status}",
        f"Default secret backend: {backend}",
        f"Ready local slots: {_format_slot_list(ready_local, by_id)}",
        f"Discovered local models: {', '.join(discovered) if discovered else 'none'}",
        f"Ready cloud slots: {_format_slot_list(ready_cloud, by_id)}",
        *_format_paused_lines(redacted, by_id, show_paused=show_paused),
        f"Slots needing attention: {', '.join(attention) if attention else 'none'}",
    ]
    if next_steps:
        lines.append(f"Next steps: {next_steps[0]}")
    if saved := str(redacted.get("saved_output_path") or "").strip():
        lines.append(f"Saved report: {saved}")
    lines.append("Run with --json for full redacted diagnostics and usage_snapshot.")
    return "\n".join(lines)


__all__ = ["format_doctor_summary"]
