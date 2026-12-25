"""Read-only local runtime VRAM residency probe (Ollama ``/api/ps``) with safe fallback."""

from __future__ import annotations

import json
import sys
from collections.abc import Collection, Mapping
from typing import Any
from urllib import parse as urllib_parse

from adapters.onboarding_parts.slots import match_local_model_tag, normalize_host_endpoint
from adapters.quota_parts.buckets import is_loopback_endpoint
from adapters.transport import DEFAULT_USER_AGENT, HttpProbeCallable, urllib_http_get_probe

DEFAULT_VRAM_PROBE_TIMEOUT_SECONDS = 2  # safety-invariant: bounded loopback /api/ps probe timeout
_HTTP_OK_MIN = 200
_HTTP_OK_MAX = 299


def build_ollama_ps_url(endpoint_url: str | None) -> str | None:
    """Derive ``<scheme>://<host>/api/ps`` for a loopback local inference endpoint."""
    norm = normalize_host_endpoint(endpoint_url) if isinstance(endpoint_url, str) else None
    if not norm or not is_loopback_endpoint(norm):
        return None
    parsed = urllib_parse.urlsplit(norm)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    return urllib_parse.urlunsplit((parsed.scheme.lower(), parsed.netloc, "/api/ps", "", ""))


def parse_ollama_ps_models(raw_body: str) -> list[str] | None:
    """Parse Ollama ``/api/ps`` JSON into loaded model tags, or None when unparseable."""
    if not isinstance(raw_body, str) or not raw_body.strip():
        return None
    try:
        parsed = json.loads(raw_body)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, Mapping):
        return None
    models = parsed.get("models")
    if not isinstance(models, list):
        return None
    tags: list[str] = []
    for item in models:
        if not isinstance(item, Mapping):
            continue
        for key in ("name", "model"):
            val = item.get(key)
            if isinstance(val, str) and val.strip() and val.strip() not in tags:
                tags.append(val.strip())
    return tags


def probe_loaded_local_models(
    endpoint_url: str | None,
    *,
    probe_transport: HttpProbeCallable | None = None,
    timeout_seconds: int = DEFAULT_VRAM_PROBE_TIMEOUT_SECONDS,
) -> set[str] | None:
    """Query Ollama ``/api/ps`` read-only (zero tokens), returning None when unavailable."""
    ps_url = build_ollama_ps_url(endpoint_url)
    if not ps_url:
        return None
    if probe_transport is None and "unittest" in sys.modules:
        return None
    probe_fn = probe_transport or urllib_http_get_probe
    headers = {"Accept": "application/json", "User-Agent": DEFAULT_USER_AGENT}
    try:
        resp = probe_fn(ps_url, headers, max(1, int(timeout_seconds)))
    except Exception:  # noqa: BLE001
        return None
    status = getattr(resp, "status_code", None)
    body = getattr(resp, "body", None)
    if not isinstance(status, int) or not (_HTTP_OK_MIN <= status <= _HTTP_OK_MAX):
        return None
    parsed = parse_ollama_ps_models(str(body or ""))
    return set(parsed) if parsed is not None else None


def is_model_loaded_in_vram(
    model_tag: str | None,
    loaded_models: Collection[str] | None,
) -> bool | None:
    """Return True when ``model_tag`` is resident in VRAM, False when cold, None if unknown."""
    if loaded_models is None:
        return None
    clean_tag = str(model_tag or "").strip()
    if not clean_tag:
        return None
    candidates = [str(m).strip() for m in loaded_models if str(m).strip()]
    return match_local_model_tag(clean_tag, candidates) is not None


def loaded_models_from_runtimes(runtimes: Any) -> set[str] | None:
    """Extract resident VRAM model tags collected across reachable local runtimes."""
    if not isinstance(runtimes, list | tuple):
        return None
    found: set[str] = set()
    any_probed = False
    for rt in runtimes:
        if not isinstance(rt, Mapping) or not rt.get("reachable"):
            continue
        raw_loaded = rt.get("loaded_models")
        if isinstance(raw_loaded, list | tuple | set | frozenset):
            any_probed = True
            found.update(str(m).strip() for m in raw_loaded if str(m).strip())
    return found if any_probed else None


def _resolve_local_endpoint(
    slot_id: str,
    d_ovr: Mapping[str, Any] | None,
    entry: Mapping[str, Any] | None,
    ctx: Mapping[str, Any],
) -> str | None:
    for raw in (
        d_ovr.get("endpoint_url") if isinstance(d_ovr, Mapping) else None,
        (ctx.get("resolved_local_endpoints") or {}).get(slot_id),
        entry.get("endpoint_url") if isinstance(entry, Mapping) else None,
    ):
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _resolve_local_tag(
    active: Mapping[str, Any],
    slot_id: str,
    d_ovr: Mapping[str, Any] | None,
    entry: Mapping[str, Any] | None,
    ctx: Mapping[str, Any],
) -> str:
    for raw in (
        d_ovr.get("upstream_model") if isinstance(d_ovr, Mapping) else None,
        active.get("upstream_model_override"),
        (ctx.get("resolved_local_models") or {}).get(slot_id),
        (ctx.get("slot_upstream_models") or {}).get(slot_id),
        entry.get("upstream_model") if isinstance(entry, Mapping) else None,
    ):
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return ""


def resolve_live_local_load_state(
    active: dict[str, Any],
    slot_id: str,
    d_ovr: Mapping[str, Any] | None,
    ctx: Mapping[str, Any],
    *,
    slot_entry: Mapping[str, Any] | None = None,
) -> None:
    """Refresh ``local_load_state`` via live ``/api/ps`` before executing a local drafter job."""
    if slot_id not in (ctx.get("local_slot_set") or set()):
        return
    shared_kw = ctx.get("shared_loop_kwargs") or {}
    ep = _resolve_local_endpoint(slot_id, d_ovr, slot_entry, ctx)
    loaded = probe_loaded_local_models(ep, probe_transport=shared_kw.get("probe_transport"))
    if loaded is None:
        if "local_load_state" not in active:
            is_cold = bool(active.get("local_cold_load", False))
            active["local_load_state"] = "cold_load" if is_cold else "preloaded_warm"
        return
    tag = _resolve_local_tag(active, slot_id, d_ovr, slot_entry, ctx)
    resident = is_model_loaded_in_vram(tag, loaded)
    if resident is not None:
        active["local_cold_load"] = not resident
        active["local_load_state"] = "preloaded_warm" if resident else "cold_load"


def _canonical_local_endpoint(raw: Any) -> str:
    """Normalize local loopback endpoints so ``localhost`` and ``127.0.0.1`` match identically."""
    norm = normalize_host_endpoint(str(raw)) if isinstance(raw, str) and raw.strip() else None
    if not norm:
        return ""
    parsed = urllib_parse.urlsplit(norm)
    host = "localhost" if (parsed.hostname or "").lower() == "127.0.0.1" else parsed.hostname or ""
    netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    return urllib_parse.urlunsplit((parsed.scheme.lower(), netloc, parsed.path.rstrip("/"), "", ""))


def deduplicate_local_slots(
    local_slots: Any,
    *,
    resolved_endpoints: Mapping[str, str],
    resolved_models: Mapping[str, str],
    by_id: Mapping[str, Mapping[str, Any]],
    preferred_slot_id: str = "local_gpu_default",
) -> tuple[list[str], list[dict[str, Any]]]:
    """Deduplicate local slots resolving to identical ``(endpoint_url, upstream_model)`` pairs."""
    groups: dict[tuple[str, str], list[str]] = {}
    raw_meta: dict[str, tuple[str, str]] = {}
    for sid in local_slots:
        entry = by_id.get(sid, {})
        ep = str(resolved_endpoints.get(sid) or entry.get("endpoint_url") or "").strip()
        mod = str(resolved_models.get(sid) or entry.get("upstream_model") or "").strip()
        raw_meta[sid] = (ep, mod)
        norm_ep = _canonical_local_endpoint(ep)
        key = (norm_ep, mod.lower()) if norm_ep else (f"__slot__:{sid}", "")
        groups.setdefault(key, []).append(sid)
    kept_set: set[str] = set()
    skipped: list[dict[str, Any]] = []
    for members in groups.values():
        keeper = preferred_slot_id if preferred_slot_id in members else members[0]
        kept_set.add(keeper)
        for sid in members:
            if sid != keeper:
                ep, mod = raw_meta[sid]
                skipped.append(
                    {
                        "slot_id": sid,
                        "kept_slot_id": keeper,
                        "endpoint_url": ep,
                        "upstream_model": mod or None,
                        "reason": "duplicate_local_endpoint_model",
                    }
                )
    return [sid for sid in local_slots if sid in kept_set], skipped


__all__ = [
    "DEFAULT_VRAM_PROBE_TIMEOUT_SECONDS",
    "build_ollama_ps_url",
    "deduplicate_local_slots",
    "is_model_loaded_in_vram",
    "loaded_models_from_runtimes",
    "parse_ollama_ps_models",
    "probe_loaded_local_models",
    "resolve_live_local_load_state",
]
