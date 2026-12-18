"""Secret-backend handoff for triage slot calls.

Reuses the gate-loop ``secret_ref`` rewrite so catalog slots resolve through the
selected backend, then the next ready backend from ``catalogs/secrets.json``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.contracts import parse_secret_ref
from adapters.model_check_parts.loop_fallback import _apply_secret_backend_override
from adapters.secret_parts.keyring import OsKeyringSecretResolver

_FALLBACK_RANK = 99


def probe_ready_backends(environ: Mapping[str, str]) -> dict[str, bool]:
    """Return readiness for the active fast-path backends."""
    session = str(environ.get("BW_SESSION", "")).strip()
    return {
        "bitwarden": bool(session),
        "os_keyring": _keyring_importable(),
        "local_env": True,
    }


def active_backend_ids(secrets_catalog: Mapping[str, Any] | None) -> list[str]:
    """Return active secret backends ordered by ``preference_rank``."""
    raw = secrets_catalog.get("adapters") if isinstance(secrets_catalog, Mapping) else None
    if not isinstance(raw, list):
        return []
    entries = [
        item
        for item in raw
        if isinstance(item, Mapping) and str(item.get("status") or "") == "active"
    ]
    entries.sort(key=lambda item: (_rank(item), str(item.get("id") or "")))
    return [adapter_id for item in entries if (adapter_id := str(item.get("id") or "").strip())]


def select_handoff_backend(
    explicit: str | None,
    secrets_catalog: Mapping[str, Any] | None,
    *,
    ready: Mapping[str, bool],
) -> str:
    """Return the explicit backend or the first ready active backend."""
    ranked = active_backend_ids(secrets_catalog)
    clean = str(explicit or "").strip()
    if clean:
        if ranked and clean not in ranked:
            names = ", ".join(ranked)
            raise ValueError(
                "Use an active secret backend from catalogs/secrets.json. "
                f"Active backends: {names}."
            )
        return clean
    for adapter_id in ranked:
        if ready.get(adapter_id):
            return adapter_id
    return ranked[0] if ranked else ""


def attempt_order(
    explicit: str,
    ready: Mapping[str, bool],
    ranked: Sequence[str],
    declared: str,
) -> list[str]:
    """Place the selected backend first, then every other ready backend."""
    ordered: list[str] = []
    if explicit:
        ordered.append(explicit)
    for adapter_id in ranked:
        if ready.get(adapter_id) and adapter_id not in ordered:
            ordered.append(adapter_id)
    if declared and declared not in ordered:
        ordered.append(declared)
    return ordered


def declared_backend(secret_ref: str) -> str:
    """Return the adapter id declared on a catalog ``secret_ref``."""
    if not secret_ref.strip():
        return ""
    try:
        return parse_secret_ref(secret_ref).adapter_id
    except ValueError:
        return ""


def handoff_secret_ref(entry: Mapping[str, Any], backend: str) -> str | None:
    """Rewrite one slot ``secret_ref`` onto ``backend`` with the gate-loop helper."""
    slot_id = str(entry.get("model_id") or "").strip()
    if not slot_id or not backend:
        return None
    updated = _apply_secret_backend_override(slot_id, None, {"models": [entry]}, backend)
    if not isinstance(updated, Mapping):
        return None
    ref = updated.get("secret_ref")
    if isinstance(ref, str) and ref.strip():
        return ref.strip()
    return None


def _rank(entry: Mapping[str, Any]) -> int:
    """Return a catalog preference rank, using a high rank when the field is absent."""
    raw = entry.get("preference_rank")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return raw
    return _FALLBACK_RANK


def _keyring_importable() -> bool:
    """Return True when the OS keyring backend reports ready."""
    ready = OsKeyringSecretResolver().check_backend_readiness()
    return bool(ready.get("available"))
