"""Helper functions for local model resolution and doctor diagnostics."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .slots import _slot_default_upstream_model, match_local_model_tag


def local_runtime_action_message(
    endpoint_url: str | None,
    requested_model: str | None,
    discovered_models: Sequence[str],
    *,
    reachable: bool,
) -> str | None:
    """Return one plain-English PowerShell-safe action line when a local endpoint needs help."""
    target = (endpoint_url or "your local endpoint").strip()
    if not reachable:
        return (
            f"Start your local model server at {target} or set "
            '$env:MPROVENAI_LOCAL_ENDPOINT = "<url>".'
        )
    req = requested_model.strip() if isinstance(requested_model, str) else ""
    if not req or match_local_model_tag(req, discovered_models) is not None:
        return None
    if discovered_models:
        sample = str(discovered_models[0]).strip()
        return (
            f'Local model "{req}" is absent at {target}; set '
            f'$env:MPROVENAI_LOCAL_MODEL = "{sample}" or load "{req}".'
        )
    return f'Local endpoint {target} returned zero models; load "{req}" and rerun doctor.'


def paused_slot_diag(
    model_id: str, upstream: str | None, kind: str, status_reason: str | None
) -> dict[str, Any]:
    """Return a standardized doctor diagnostic entry for a paused slot."""
    return {
        "model_id": model_id,
        "upstream_model": upstream,
        "runtime_kind": kind,
        "health_status": "unavailable",
        "paused": True,
        "status_reason": status_reason,
        "secret_resolved": False,
        "resolved_secret_backend": None,
        "reason": status_reason or "paused",
    }


def local_slot_health(
    model_id: str, status_reason: str | None, ctx: Mapping[str, Any]
) -> tuple[bool, str]:
    """Compute ``(healthy, reason)`` for one non-paused local slot."""
    if model_id in ctx["reachable_local"]:
        if model_id in ctx.get("missing_local_model_slots", set()):
            return True, "local reachable (configured model absent)"
        return True, "local reachable"
    return False, (f"local offline ({status_reason})" if status_reason else "local offline")


def resolve_runtime_local_models(
    runtimes: Sequence[Mapping[str, Any]],
    entries_by_id: Mapping[str, Mapping[str, Any]],
    profiles_map: Mapping[tuple[str, str], Mapping[str, Any]],
    *,
    local_model: str | None,
    local_endpoint: str | None,
) -> tuple[dict[str, str], set[str], str | None]:
    """Resolve discovered local tags, missing-model slot IDs, and one plain-English action."""
    resolved: dict[str, str] = {}
    missing_slots: set[str] = set()
    action: str | None = None
    any_reachable = any(bool(rt.get("reachable")) for rt in runtimes)
    for rt in runtimes:
        tags = list(rt.get("installed_models") or ())
        endpoint = str(rt.get("endpoint_url") or "").strip() or None
        if not rt.get("reachable"):
            continue
        for sid in rt.get("slot_ids") or ():
            slot_id = str(sid).strip()
            entry = entries_by_id.get(slot_id, {})
            req = local_model or _slot_default_upstream_model(entry, profiles_map)
            matched = match_local_model_tag(req, tags)
            if matched:
                resolved[slot_id] = matched
            elif local_model:
                missing_slots.add(slot_id)
                if action is None:
                    action = local_runtime_action_message(
                        endpoint, local_model, tags, reachable=True
                    )
    if not any_reachable and local_endpoint and action is None:
        action = local_runtime_action_message(local_endpoint, local_model, (), reachable=False)
    return resolved, missing_slots, action


def paused_slot_details(diags: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Collect structured paused-slot metadata for doctor summaries and JSON output."""
    return [
        {
            "model_id": str(d["model_id"]),
            "upstream_model": d.get("upstream_model"),
            "status_reason": d.get("status_reason") or "paused",
        }
        for d in diags
        if d.get("paused")
    ]


def doctor_status_and_action(
    rl: Sequence[str],
    rc: Sequence[str],
    backends: Sequence[Mapping[str, Any]],
    default_b: Any,
    *,
    local_action: str | None,
) -> tuple[str, list[str]]:
    """Compute doctor status and at most one action line when intervention is needed."""
    active_ids = [str(b["adapter_id"]) for b in backends if b.get("status") == "active"]
    b_def = str(default_b) if default_b else (active_ids[0] if active_ids else "catalog backend")
    if rl and rc:
        status = "ready_local_and_cloud"
    elif rl:
        status = "ready_local_only"
    elif rc:
        status = "ready_cloud_only"
    else:
        b_list = ", ".join(active_ids) or b_def
        step = local_action or f"Add key in {b_list} (default: {b_def}), or start local."
        return "needs_setup", [step]
    return status, ([local_action] if local_action else [])
