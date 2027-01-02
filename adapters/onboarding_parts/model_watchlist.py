"""Atomic runtime outage watchlist tracking ``temporarily_unavailable`` models."""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.onboarding_parts.watchlist_policy import (
    DEFAULT_RESILIENCE_PATH,
    OutageWatchlistPolicy,
    load_outage_watchlist_policy,
    outage_watchlist_policy_from_catalog,
)
from mprovenAI.harness.runtime_policy import redact_payload_values

LIFECYCLE_CANDIDATE = "candidate"
LIFECYCLE_TEMPORARILY_UNAVAILABLE = "temporarily_unavailable"

DEFAULT_MODEL_WATCHLIST_PATH = Path("ledger/model_watchlist.json")
MODEL_WATCHLIST_ENV = "MPROVEN_MODEL_WATCHLIST_PATH"

_LOCAL_SECRET_REASONS: frozenset[str] = frozenset(
    {
        "missing_secret",
        "secret_unavailable",
        "secret_unresolved",
        "secret_not_found",
        "secret_resolution_failed",
        "vault_locked",
        "bitwarden_locked",
        "local_secret_error",
    }
)
_LOCAL_SECRET_DETAIL_MARKERS: tuple[str, ...] = (
    "missing_secret",
    "secret_unavailable",
    "ephemeral environment variable",
    "secret://",
    "bitwarden vault is locked",
    "bitwarden cli unavailable",
    "bitwarden item",
    "os keyring entry",
    "secret_ref adapter",
    "secret resolver",
    "keyring' package is absent",
)


def is_local_secret_error(failure_reason: str = "", detail: str = "") -> bool:
    """Return True when reason or detail reflects a local secret or vault config error."""
    reason_l = failure_reason.strip().lower()
    if reason_l in _LOCAL_SECRET_REASONS:
        return True
    combined = f"{reason_l} {detail.strip().lower()}".strip()
    return any(marker in combined for marker in _LOCAL_SECRET_DETAIL_MARKERS)


def is_non_chat_watchlist_model(
    upstream_model: str, provider: str = "", *, catalogs_dir: Path | None = None
) -> bool:
    """Return True when ``upstream_model`` classifies outside the chat modality."""
    from adapters.eval_parts.execution.modality import classify_model_modality  # noqa: PLC0415

    clean = upstream_model.strip()
    if not clean:
        return False
    return classify_model_modality(clean, provider, catalogs_dir=catalogs_dir) != "chat"


def prune_non_chat_watchlist_entries(
    state: dict[str, Any], *, catalogs_dir: Path | None = None
) -> list[dict[str, Any]]:
    """Remove non-chat modality models from ``state['entries']`` ahead of probing."""
    entries = state.get("entries")
    if not isinstance(entries, dict):
        return []
    pruned: list[dict[str, Any]] = []
    for key in sorted(entries):
        entry = entries.get(key)
        if not isinstance(entry, Mapping):
            continue
        prov = str(entry.get("provider") or "").strip()
        up = str(entry.get("upstream_model") or "").strip()
        if is_non_chat_watchlist_model(up, prov, catalogs_dir=catalogs_dir):
            entries.pop(key, None)
            pruned.append({"provider": prov, "upstream_model": up, "reason": "skipped_by_modality"})
    return pruned


def watchlist_key(provider: str, upstream_model: str) -> str:
    """Return canonical lowercase key ``provider|upstream_model`` for outage tracking."""
    return f"{provider.strip().lower()}|{upstream_model.strip().lower()}"


def compute_watchlist_backoff_seconds(
    consecutive_outage_probes: int, policy: OutageWatchlistPolicy | None = None
) -> int:
    """Compute backed-off re-probe interval in seconds from declarative resilience policy."""
    pol = policy or load_outage_watchlist_policy()
    schedule = pol.backoff_schedule_seconds or (21600, 86400, 259200)
    idx = min(max(0, int(consecutive_outage_probes) - 1), len(schedule) - 1)
    return int(schedule[idx])


def resolve_model_watchlist_path(
    watchlist_path: Path | str | None = None, *, workspace_root: Path | None = None
) -> Path | None:
    """Resolve ``ledger/model_watchlist.json`` outside ``catalogs/`` with test isolation."""
    if watchlist_path is not None:
        return Path(watchlist_path)
    if override := os.environ.get(MODEL_WATCHLIST_ENV, "").strip():
        return Path(override)
    if "unittest" in sys.modules:
        return None
    return (workspace_root or Path(".")) / DEFAULT_MODEL_WATCHLIST_PATH


def _empty_watchlist() -> dict[str, Any]:
    return {"version": 1, "entries": {}, "recent_graduations": []}


def load_model_watchlist(path: Path | None) -> dict[str, Any]:
    """Read an existing runtime outage watchlist without mutating any catalog."""
    if path is None or not path.is_file():
        return _empty_watchlist()
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _empty_watchlist()
    if not isinstance(parsed, Mapping):
        return _empty_watchlist()
    raw_entries = parsed.get("entries")
    entries = (
        {str(k): dict(v) for k, v in raw_entries.items() if isinstance(v, Mapping)}
        if isinstance(raw_entries, Mapping)
        else {}
    )
    raw_grads = parsed.get("recent_graduations")
    grads = (
        [dict(item) for item in raw_grads if isinstance(item, Mapping)]
        if isinstance(raw_grads, list)
        else []
    )
    return {"version": 1, "entries": entries, "recent_graduations": grads[-25:]}


def save_model_watchlist(path: Path | None, state: Mapping[str, Any]) -> None:
    """Atomically persist redacted outage watchlist state strictly outside ``catalogs/``."""
    if path is None:
        return
    if "catalogs" in [part.lower() for part in path.resolve().parts]:
        raise ValueError(f"model watchlist path must stay outside catalogs/: {path}")
    redacted = redact_payload_values(
        {
            "version": 1,
            "entries": dict(state.get("entries") or {}),
            "recent_graduations": list(state.get("recent_graduations") or ())[-25:],
        },
        redact_pii=True,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(dict(redacted), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _utc_iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def record_watchlist_outage(  # noqa: PLR0913
    state: dict[str, Any],
    *,
    provider: str,
    upstream_model: str,
    slot_id: str | None = None,
    status_code: int | None = None,
    failure_reason: str = "",
    fault_class: str = "",
    detail: str = "",
    now: float | None = None,
    policy: OutageWatchlistPolicy | None = None,
) -> dict[str, Any] | None:
    """Record or escalate one ``temporarily_unavailable`` outage watchlist entry."""
    clean_prov, clean_up = provider.strip(), upstream_model.strip()
    if not clean_prov or not clean_up:
        return None
    if is_local_secret_error(failure_reason, detail):
        return None
    key = watchlist_key(clean_prov, clean_up)
    entries = state.setdefault("entries", {})
    if is_non_chat_watchlist_model(clean_up, clean_prov):
        entries.pop(key, None)
        return None
    moment = time.time() if now is None else float(now)
    prev = entries.get(key) if isinstance(entries.get(key), Mapping) else {}
    probes = max(0, int(prev.get("consecutive_outage_probes") or 0)) + 1
    interval = compute_watchlist_backoff_seconds(probes, policy)
    next_epoch = round(moment + interval, 3)
    record: dict[str, Any] = {
        "provider": clean_prov,
        "upstream_model": clean_up,
        "slot_id": str(slot_id or prev.get("slot_id") or "").strip() or None,
        "lifecycle_state": LIFECYCLE_TEMPORARILY_UNAVAILABLE,
        "consecutive_outage_probes": probes,
        "probe_interval_seconds": interval,
        "first_outage_at_utc": str(prev.get("first_outage_at_utc") or _utc_iso(moment)),
        "last_outage_at_utc": _utc_iso(moment),
        "last_outage_epoch": round(moment, 3),
        "next_probe_epoch": next_epoch,
        "next_probe_at_utc": _utc_iso(next_epoch),
        "last_http_status": status_code,
        "failure_reason": failure_reason.strip() or "model_unavailable",
        "fault_class": fault_class.strip() or "UPSTREAM_PROVIDER_FAULT",
        "last_error_reason": (detail or failure_reason).strip()[:240],
    }
    entries[key] = record
    return record


def graduate_watchlist_model(
    state: dict[str, Any],
    *,
    provider: str,
    upstream_model: str,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Graduate a recovered watchlist model back to ``candidate`` state."""
    entries = state.get("entries")
    if not isinstance(entries, dict):
        return None
    key = watchlist_key(provider, upstream_model)
    removed = entries.pop(key, None)
    if not isinstance(removed, Mapping):
        return None
    moment = time.time() if now is None else float(now)
    graduation = {
        "provider": str(removed.get("provider") or provider).strip(),
        "upstream_model": str(removed.get("upstream_model") or upstream_model).strip(),
        "slot_id": removed.get("slot_id"),
        "lifecycle_state": LIFECYCLE_CANDIDATE,
        "previous_outage_probes": int(removed.get("consecutive_outage_probes") or 1),
        "graduated_at_utc": _utc_iso(moment),
    }
    grads = state.setdefault("recent_graduations", [])
    if isinstance(grads, list):
        grads.append(graduation)
        del grads[:-25]
    return graduation


def active_watchlist_keys(
    state: Mapping[str, Any], *, now: float | None = None, exclude_due: bool = False
) -> set[tuple[str, str]]:
    """Return ``(provider_lower, upstream_lower)`` pairs currently on the outage watchlist."""
    moment = time.time() if now is None else float(now)
    entries = state.get("entries")
    if not isinstance(entries, Mapping):
        return set()
    keys: set[tuple[str, str]] = set()
    for entry in entries.values():
        if not isinstance(entry, Mapping):
            continue
        next_ep = float(entry.get("next_probe_epoch") or 0.0)
        if exclude_due and next_ep <= moment:
            continue
        prov = str(entry.get("provider") or "").strip().lower()
        up = str(entry.get("upstream_model") or "").strip().lower()
        if prov and up:
            keys.add((prov, up))
    return keys


def list_due_watchlist_entries(
    state: Mapping[str, Any], *, now: float | None = None
) -> list[dict[str, Any]]:
    """Return watchlist entries whose backed-off re-probe interval has elapsed."""
    moment = time.time() if now is None else float(now)
    entries = state.get("entries")
    if not isinstance(entries, Mapping):
        return []
    due = [
        dict(entry)
        for entry in entries.values()
        if isinstance(entry, Mapping) and float(entry.get("next_probe_epoch") or 0.0) <= moment
    ]
    due.sort(key=lambda r: (float(r.get("next_probe_epoch") or 0.0), str(r.get("provider") or "")))
    return due


def summarize_watchlist_state(
    state: Mapping[str, Any], *, now: float | None = None
) -> dict[str, Any]:
    """Build a compact read-only watchlist summary for doctor diagnostics and JSON output."""
    moment = time.time() if now is None else float(now)
    raw = state.get("entries")
    rows: list[dict[str, Any]] = []
    if isinstance(raw, Mapping):
        for entry in raw.values():
            if not isinstance(entry, Mapping):
                continue
            next_ep = float(entry.get("next_probe_epoch") or 0.0)
            rows.append({**dict(entry), "due_for_probe": next_ep <= moment})
    rows.sort(
        key=lambda r: (
            not bool(r["due_for_probe"]),
            r.get("provider", ""),
            r.get("upstream_model", ""),
        )
    )
    return {
        "count": len(rows),
        "due_count": sum(1 for r in rows if r["due_for_probe"]),
        "entries": rows,
        "recent_graduations": list(state.get("recent_graduations") or ())[-5:],
        "catalogs_mutated": False,
    }


__all__ = [
    "DEFAULT_MODEL_WATCHLIST_PATH",
    "DEFAULT_RESILIENCE_PATH",
    "MODEL_WATCHLIST_ENV",
    "OutageWatchlistPolicy",
    "active_watchlist_keys",
    "compute_watchlist_backoff_seconds",
    "graduate_watchlist_model",
    "is_local_secret_error",
    "is_non_chat_watchlist_model",
    "list_due_watchlist_entries",
    "load_model_watchlist",
    "load_outage_watchlist_policy",
    "outage_watchlist_policy_from_catalog",
    "prune_non_chat_watchlist_entries",
    "record_watchlist_outage",
    "resolve_model_watchlist_path",
    "save_model_watchlist",
    "summarize_watchlist_state",
    "watchlist_key",
]
