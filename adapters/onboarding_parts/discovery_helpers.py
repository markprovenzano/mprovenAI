"""Helper functions for local model resolution and doctor diagnostics."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .local_vram import probe_loaded_local_models
from .slots import (
    _slot_default_upstream_model,
    candidate_local_endpoints,
    catalog_local_probe_endpoints,
    match_local_model_tag,
)

_DEFAULT_ROUTING_FEEDBACK_PATH = Path("ledger/routing_feedback.json")
_ROUTING_FEEDBACK_ENV = "MPROVEN_ROUTING_FEEDBACK_PATH"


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


def probe_local_runtime_group(
    adapter: Any,
    key: tuple[str, str],
    slots: Sequence[Mapping[str, Any]],
    opts: tuple[Any, ...],
    profiles_map: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Probe one grouped local runtime across env override and cataloged endpoints."""
    atype = key[0]
    extra = catalog_local_probe_endpoints(slots, profiles_map)
    cands = candidate_local_endpoints(atype, key[1], opts[0], opts[3], extra_endpoints=extra)
    probe, chosen, ok, tags = {}, (cands[0] if cands else None), False, []
    pkw = {"timeout_seconds": max(1, int(opts[1])), "probe_transport": opts[2]}
    for cand in cands:
        probe = adapter.probe_endpoint_reachability(slots[0], endpoint_url_override=cand, **pkw)
        chosen = cand
        if probe.get("reachable"):
            ok, tags = True, list(dict.fromkeys(map(str, probe.get("discovered_models", []))))
            break
    loaded_tags: list[str] | None = None
    if ok and atype == "ollama" and chosen:
        probed_loaded = probe_loaded_local_models(
            chosen, probe_transport=opts[2], timeout_seconds=max(1, int(opts[1]))
        )
        if probed_loaded is not None:
            loaded_tags = sorted(probed_loaded)
    return {
        "adapter_type": atype,
        "slot_ids": [str(s["model_id"]) for s in slots],
        "endpoint_url": chosen,
        "candidate_endpoints": cands,
        "reachable": ok,
        "installed_models": tags,
        "loaded_models": loaded_tags,
        "error": None if ok else (probe.get("error") or "local endpoint_url absent"),
        "next_steps": [f"Local {atype} ready." if ok else f"Start {atype} or use cloud."],
    }


def _resolve_slot_local_tag(
    tags: Sequence[str],
    entry: Mapping[str, Any],
    profiles_map: Mapping[tuple[str, str], Mapping[str, Any]],
    *,
    local_model: str | None,
    discovered_endpoint: str | None,
) -> tuple[str | None, bool]:
    """Resolve one slot's model tag against ``tags``, returning ``(matched, is_missing)``."""
    req = local_model or _slot_default_upstream_model(entry, profiles_map)
    matched = match_local_model_tag(req, tags)
    if matched:
        return matched, False
    if local_model:
        return None, True
    configured_ep = str(entry.get("endpoint_url") or "").strip().rstrip("/")
    actual_ep = (discovered_endpoint or "").strip().rstrip("/")
    alt_endpoint = bool(actual_ep and configured_ep and actual_ep != configured_ep)
    if tags and (not req or alt_endpoint):
        return str(tags[0]).strip(), False
    return None, False


def resolve_runtime_local_models(
    runtimes: Sequence[Mapping[str, Any]],
    entries_by_id: Mapping[str, Mapping[str, Any]],
    profiles_map: Mapping[tuple[str, str], Mapping[str, Any]],
    *,
    local_model: str | None,
    local_endpoint: str | None,
) -> tuple[dict[str, str], dict[str, str], set[str], str | None]:
    """Resolve discovered local tags, reachable endpoints, missing slots, and one action."""
    resolved: dict[str, str] = {}
    resolved_endpoints: dict[str, str] = {}
    missing_slots: set[str] = set()
    action: str | None = None
    any_reachable = any(bool(rt.get("reachable")) for rt in runtimes)
    for rt in runtimes:
        if not rt.get("reachable"):
            continue
        tags = list(rt.get("installed_models") or ())
        endpoint = str(rt.get("endpoint_url") or "").strip() or None
        for sid in rt.get("slot_ids") or ():
            slot_id = str(sid).strip()
            if endpoint:
                resolved_endpoints[slot_id] = endpoint
            matched, is_missing = _resolve_slot_local_tag(
                tags,
                entries_by_id.get(slot_id, {}),
                profiles_map,
                local_model=local_model,
                discovered_endpoint=endpoint,
            )
            if matched:
                resolved[slot_id] = matched
            elif is_missing:
                missing_slots.add(slot_id)
                action = action or local_runtime_action_message(
                    endpoint, local_model, tags, reachable=True
                )
    if not any_reachable and local_endpoint and action is None:
        action = local_runtime_action_message(local_endpoint, local_model, (), reachable=False)
    return resolved, resolved_endpoints, missing_slots, action


def _read_feedback_file(path: Path) -> Mapping[str, Any] | None:
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    ok = isinstance(parsed, Mapping) and ("slot_outcomes" in parsed or "observed_usage" in parsed)
    return dict(parsed) if ok else None


def resolve_doctor_feedback(
    routing_feedback: Mapping[str, Any] | None = None,
    routing_feedback_path: Path | str | None = None,
) -> Mapping[str, Any] | None:
    """Resolve optional routing feedback for paused-slot provider diagnostics."""
    if isinstance(routing_feedback, Mapping):
        return routing_feedback
    if routing_feedback_path is not None:
        return _read_feedback_file(Path(routing_feedback_path))
    override = os.environ.get(_ROUTING_FEEDBACK_ENV, "").strip()
    if override:
        return _read_feedback_file(Path(override))
    if "unittest" in sys.modules:
        return None
    return _read_feedback_file(_DEFAULT_ROUTING_FEEDBACK_PATH)


def _observed_slot_error(
    model_id: str, feedback: Mapping[str, Any] | None
) -> tuple[int | None, str | None]:
    if not isinstance(feedback, Mapping):
        return None, None
    outcomes = feedback.get("slot_outcomes")
    row = outcomes.get(model_id) if isinstance(outcomes, Mapping) else None
    if not isinstance(row, Mapping):
        return None, None
    raw_code = row.get("last_http_status", row.get("status_code"))
    code = int(raw_code) if isinstance(raw_code, int) and not isinstance(raw_code, bool) else None
    raw_reason = (
        row.get("last_error_reason") or row.get("failure_reason") or row.get("quarantine_reason")
    )
    reason = str(raw_reason).strip() if isinstance(raw_reason, str) and raw_reason.strip() else None
    return code, reason


def paused_slot_details(
    diags: Sequence[Mapping[str, Any]],
    routing_feedback: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Collect structured paused-slot metadata plus any recorded provider error reason."""
    details: list[dict[str, Any]] = []
    for d in diags:
        if not d.get("paused"):
            continue
        mid = str(d["model_id"])
        code, err_reason = _observed_slot_error(mid, routing_feedback)
        row: dict[str, Any] = {
            "model_id": mid,
            "upstream_model": d.get("upstream_model"),
            "status_reason": d.get("status_reason") or "paused",
        }
        if code is not None:
            row["last_http_status"] = code
        if err_reason is not None:
            row["last_error_reason"] = err_reason
        details.append(row)
    return details


DEFAULT_OLLAMA_RECOMMENDED_CONTEXT = 32768
DEFAULT_OLLAMA_MIN_CONTEXT_WARNING = 16384


def ollama_context_advisory(
    runtimes: Sequence[Mapping[str, Any]],
    env_getter: Any = None,
) -> str | None:
    """Return a concise affirmative advisory when an active Ollama runtime may cap context."""
    has_ollama = any(
        isinstance(rt, Mapping)
        and bool(rt.get("reachable"))
        and str(rt.get("adapter_type") or "").strip().lower() == "ollama"
        for rt in runtimes
    )
    if not has_ollama:
        return None
    getter = env_getter or os.environ.get
    raw = getter("OLLAMA_CONTEXT_LENGTH")
    clean = str(raw).strip() if isinstance(raw, str) else ""
    if not clean:
        return (
            "Ollama context advisory: set "
            f"OLLAMA_CONTEXT_LENGTH={DEFAULT_OLLAMA_RECOMMENDED_CONTEXT} (or higher) "
            "in the Ollama server environment so local prompts retain full cataloged context."
        )
    try:
        configured = int(clean)
    except ValueError:
        return (
            f"Ollama context advisory: OLLAMA_CONTEXT_LENGTH={clean!r} is non-numeric; set "
            f"OLLAMA_CONTEXT_LENGTH={DEFAULT_OLLAMA_RECOMMENDED_CONTEXT} (or higher) "
            "for full context."
        )
    if configured < DEFAULT_OLLAMA_MIN_CONTEXT_WARNING:
        return (
            f"Ollama context advisory: OLLAMA_CONTEXT_LENGTH is {configured}; raise it to "
            f"{DEFAULT_OLLAMA_RECOMMENDED_CONTEXT} or higher so local prompts retain full context."
        )
    return None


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


def resolve_default_backend(
    options: Sequence[Mapping[str, Any]], preferred: str | None
) -> str | None:
    """Resolve the active default secret backend honoring an explicit preferred override."""
    active_ids = [str(o["adapter_id"]) for o in options if str(o["status"]) == "active"]
    pref = preferred.strip() if isinstance(preferred, str) else ""
    if pref:
        if active_ids and pref not in active_ids:
            raise ValueError(f"preferred_secret_backend {pref!r} outside active: {active_ids}")
        return pref
    for o in options:
        if str(o["status"]) == "active" and o.get("environment_allowed", True):
            return str(o["adapter_id"])
    return active_ids[0] if active_ids else None
