"""Direct ``models_discovery_url`` probing with runtime template interpolation and scrubbing."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from adapters.contracts import AdapterTransportError, SecretResolver
from adapters.transport import GenericCatalogModelAdapter, HttpProbeCallable
from adapters.transport_parts.constants import HTTP_OK_MAX, HTTP_OK_MIN
from adapters.transport_parts.endpoint_vars import (
    resolve_endpoint_url_template,
    scrub_resolved_secrets,
    scrub_resolved_secrets_in_payload,
)
from adapters.transport_parts.parsing import (
    _extract_discovered_model_ids,
    _extract_discovered_model_metadata,
)


def slot_models_discovery_url(slot: Mapping[str, Any]) -> str:
    """Return the catalog ``models_discovery_url`` template when declared."""
    raw = slot.get("models_discovery_url")
    return raw.strip() if isinstance(raw, str) and raw.strip() else ""


def probe_models_discovery_url(  # noqa: PLR0913
    adapter: GenericCatalogModelAdapter,
    slot: Mapping[str, Any],
    *,
    secret_resolver: SecretResolver | None,
    environment: str,
    timeout_seconds: int,
    probe_transport: HttpProbeCallable | None = None,
) -> dict[str, Any] | None:
    """Probe a declared ``models_discovery_url`` directly, returning None when absent."""
    template = slot_models_discovery_url(slot)
    if not template:
        return None
    model_id = str(slot.get("model_id") or "").strip() or "<missing_model_id>"
    try:
        expanded, resolved = resolve_endpoint_url_template(
            template,
            slot.get("endpoint_secret_vars"),
            secret_resolver=secret_resolver,
            environment=environment,
        )
        headers = adapter._build_probe_headers(
            slot,
            secret_resolver=secret_resolver,
            environment=environment,
        )
    except (AdapterTransportError, KeyError, PermissionError, ValueError, OSError) as exc:
        safe_err = scrub_resolved_secrets(str(exc), ())
        return {
            "model_id": model_id,
            "reachable": False,
            "url": template,
            "status_code": None,
            "latency_ms": 0,
            "discovered_models": [],
            "discovered_model_metadata": {},
            "error": safe_err,
        }
    probe_fn = adapter._http_probe if probe_transport is None else probe_transport
    try:
        resp = probe_fn(expanded, headers, max(1, int(timeout_seconds)))
    except (AdapterTransportError, KeyError, PermissionError, ValueError, OSError) as exc:
        return dict(
            scrub_resolved_secrets_in_payload(
                {
                    "model_id": model_id,
                    "reachable": False,
                    "url": template,
                    "status_code": None,
                    "latency_ms": 0,
                    "discovered_models": [],
                    "discovered_model_metadata": {},
                    "error": str(exc),
                },
                resolved,
            )
        )
    ok = HTTP_OK_MIN <= int(resp.status_code) <= HTTP_OK_MAX
    payload = {
        "model_id": model_id,
        "reachable": ok,
        "url": template,
        "status_code": resp.status_code,
        "latency_ms": resp.latency_ms,
        "discovered_models": _extract_discovered_model_ids(resp.body) if ok else [],
        "discovered_model_metadata": _extract_discovered_model_metadata(resp.body) if ok else {},
        "error": None if ok else f"HTTP {resp.status_code}",
    }
    return dict(scrub_resolved_secrets_in_payload(payload, resolved))


__all__ = [
    "probe_models_discovery_url",
    "slot_models_discovery_url",
]
