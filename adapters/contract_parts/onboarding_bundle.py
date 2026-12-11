"""Multi-slot model onboarding readiness validation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .namespace import live_contract
from .requests import _apply_slot_overrides, _index_models_catalog, _resolve_adapter_for_slot
from .types import ModelAdapter, SecretResolver, _optional_clean_str


def _evaluate_single_slot_onboarding(  # noqa: PLR0913
    slot: Mapping[str, Any],
    *,
    models_by_id: Mapping[str, Mapping[str, Any]],
    adapters: ModelAdapter | Mapping[str, ModelAdapter],
    secret_resolver: SecretResolver | None,
    secrets_catalog: Mapping[str, Any] | None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    environment: str,
    probe_secrets: bool,
) -> dict[str, Any]:
    """Evaluate transport, secret, and fallback readiness for one model slot."""
    slot_id = str(slot.get("model_id", "")).strip() or "<missing_model_id>"
    adapter_type = str(slot.get("adapter_type", "")).strip()
    adapter = _resolve_adapter_for_slot(adapters, adapter_type)
    errors: list[str] = []
    if adapter is None:
        errors.append(f"matching adapter unconfigured for adapter_type {adapter_type!r}")
    else:
        errors.extend(
            adapter.check_readiness(slot, secret_resolver=secret_resolver, environment=environment)
        )
    secret_check = live_contract("validate_secret_ref_setup")(
        _optional_clean_str(slot.get("secret_ref")),
        secrets_catalog=secrets_catalog,
        onboarding_profiles=onboarding_profiles,
        secret_resolver=secret_resolver,
        environment=environment,
        probe_resolve=probe_secrets,
    )
    if not secret_check.ready:
        for err in secret_check.errors:
            if err not in errors:
                errors.append(err)
    fallbacks = live_contract("expand_catalog_fallback_chain")([slot_id], models_by_id)
    return {
        "model_id": slot_id,
        "adapter_type": adapter_type,
        "delegation_tier": _optional_clean_str(slot.get("delegation_tier")),
        "ready": not errors,
        "secret_ready": secret_check.ready,
        "secret_resolved": secret_check.resolved,
        "fallback_chain_expanded": fallbacks,
        "errors": errors,
        "setup_steps": list(secret_check.setup_steps),
        "guidance": secret_check.guidance,
    }


def validate_model_onboarding_bundle(  # noqa: PLR0913
    model_entries: Sequence[Mapping[str, Any]],
    *,
    adapters: ModelAdapter | Mapping[str, ModelAdapter],
    secret_resolver: SecretResolver | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    environment: str = "local",
    probe_secrets: bool = False,
    endpoint_url_overrides: Mapping[str, str] | None = None,
    upstream_model_overrides: Mapping[str, str] | None = None,
    secret_ref_overrides: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Validate onboarding readiness across multiple local and cloud model slots in one pass."""
    ep_map = dict(endpoint_url_overrides or {})
    up_map = dict(upstream_model_overrides or {})
    sec_map = dict(secret_ref_overrides or {})
    effective_entries = [
        _apply_slot_overrides(
            entry,
            endpoint_override=ep_map.get(str(entry.get("model_id", "")).strip()),
            upstream_override=up_map.get(str(entry.get("model_id", "")).strip()),
            secret_ref_override=sec_map.get(str(entry.get("model_id", "")).strip()),
        )
        for entry in model_entries
    ]
    models_by_id = _index_models_catalog(effective_entries)
    slots: list[dict[str, Any]] = []
    ready_slots: list[str] = []
    pending_slots: list[str] = []
    for entry in effective_entries:
        report = _evaluate_single_slot_onboarding(
            entry,
            models_by_id=models_by_id,
            adapters=adapters,
            secret_resolver=secret_resolver,
            secrets_catalog=secrets_catalog,
            onboarding_profiles=onboarding_profiles,
            environment=environment,
            probe_secrets=probe_secrets,
        )
        slots.append(report)
        if report["ready"]:
            ready_slots.append(report["model_id"])
        else:
            pending_slots.append(report["model_id"])
    return {
        "status": "ready" if (slots and not pending_slots) else "partial_or_blocked",
        "ready_slots": ready_slots,
        "pending_slots": pending_slots,
        "slots": slots,
    }
