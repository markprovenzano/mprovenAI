"""Live model completion through the catalog transport adapter."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from adapters.contracts import (
    AdapterTransportError,
    SecretResolver,
    build_model_request_from_catalog,
)
from adapters.secrets import build_default_secret_resolver_registry
from adapters.transport import GenericCatalogModelAdapter


def build_live_completer(
    models: Sequence[Mapping[str, Any]],
) -> Any:
    """Return a completer that invokes catalog slots through the shared transport."""
    by_id = {
        str(entry["model_id"]): entry
        for entry in models
        if isinstance(entry, Mapping) and str(entry.get("model_id") or "").strip()
    }
    resolver: SecretResolver = build_default_secret_resolver_registry()
    adapter = GenericCatalogModelAdapter.for_catalog_models({"models": list(by_id.values())})

    def complete(slot_id: str, prompt: str, stage: str) -> str:
        entry = by_id.get(slot_id)
        if entry is None:
            return ""
        request = build_model_request_from_catalog(
            entry,
            {"stage": stage, "instruction": prompt},
            system_instruction=prompt,
        )
        try:
            response = adapter.invoke(request, secret_resolver=resolver)
        except (AdapterTransportError, OSError, TimeoutError, ValueError, RuntimeError):
            return ""
        delta = response.delta
        if isinstance(delta, dict) and delta:
            return json.dumps(delta)
        return response.raw_text_redacted or ""

    return complete
