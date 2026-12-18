"""Live model completion through the catalog transport adapter."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from adapters.contracts import (
    AdapterTransportError,
    SecretResolver,
    build_model_request_from_catalog,
)
from adapters.secrets import build_default_secret_resolver_registry
from adapters.transport import GenericCatalogModelAdapter

from .secret_handoff import (
    active_backend_ids,
    attempt_order,
    declared_backend,
    handoff_secret_ref,
    probe_ready_backends,
    select_handoff_backend,
)

_SLOT_ERRORS = (
    AdapterTransportError,
    OSError,
    TimeoutError,
    ValueError,
    RuntimeError,
    KeyError,
)


@dataclass(frozen=True)
class CompleterConfig:
    """Optional secret handoff and transport overrides for one completer."""

    secret_backend: str | None = None
    secrets_catalog: Mapping[str, Any] | None = None
    environ: Mapping[str, str] | None = None
    ready: Mapping[str, bool] | None = None
    adapter: Any = None
    resolver: SecretResolver | None = None


def build_live_completer(
    models: Sequence[Mapping[str, Any]],
    config: CompleterConfig | None = None,
) -> Any:
    """Return a completer that rewrites ``secret_ref`` and continues after a missing secret."""
    cfg = config or CompleterConfig()
    by_id = {
        str(entry["model_id"]): entry
        for entry in models
        if isinstance(entry, Mapping) and str(entry.get("model_id") or "").strip()
    }
    catalog = cfg.secrets_catalog if isinstance(cfg.secrets_catalog, Mapping) else {"adapters": []}
    env = os.environ if cfg.environ is None else cfg.environ
    ready = cfg.ready if cfg.ready is not None else probe_ready_backends(env)
    chosen = select_handoff_backend(cfg.secret_backend, catalog, ready=ready)
    ranked = active_backend_ids(catalog)
    client = cfg.adapter or GenericCatalogModelAdapter.for_catalog_models(
        {"models": list(by_id.values())}
    )
    resolver = cfg.resolver or build_default_secret_resolver_registry(secrets_catalog=catalog)

    def complete(slot_id: str, prompt: str, stage: str) -> str:
        entry = by_id.get(slot_id)
        if entry is None:
            return ""
        return _invoke_with_handoff(client, resolver, entry, prompt, stage, chosen, ready, ranked)

    return complete


def _invoke_with_handoff(  # noqa: PLR0913, PLR0917
    adapter: Any,
    resolver: SecretResolver,
    entry: Mapping[str, Any],
    prompt: str,
    stage: str,
    explicit: str,
    ready: Mapping[str, bool],
    ranked: Sequence[str],
) -> str:
    """Try the selected backend, then each later ready backend, for one slot."""
    declared_ref = str(entry.get("secret_ref") or "").strip()
    if not declared_ref:
        return _invoke_once(adapter, resolver, entry, prompt, stage, None)
    backends = attempt_order(explicit, ready, ranked, declared_backend(declared_ref))
    for backend in backends:
        text = _invoke_once(adapter, resolver, entry, prompt, stage, backend)
        if text:
            return text
    return ""


def _invoke_once(  # noqa: PLR0913, PLR0917
    adapter: Any,
    resolver: SecretResolver,
    entry: Mapping[str, Any],
    prompt: str,
    stage: str,
    backend: str | None,
) -> str:
    """Invoke one slot once, returning an empty string when that backend is unavailable."""
    override = handoff_secret_ref(entry, backend) if backend else None
    try:
        request = build_model_request_from_catalog(
            entry,
            {"stage": stage, "instruction": prompt},
            system_instruction=prompt,
            secret_ref_override=override,
        )
        response = adapter.invoke(request, secret_resolver=resolver)
    except _SLOT_ERRORS:
        return ""
    delta = response.delta
    if isinstance(delta, dict) and delta:
        return json.dumps(delta)
    return str(response.raw_text_redacted or "")
