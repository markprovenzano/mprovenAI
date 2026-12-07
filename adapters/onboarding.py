"""Isolated edge-side guided onboarding and redacted dry-run verification helpers.

Lives strictly outside ``src/mprovenAI/`` under ``adapters/`` so core harness and pure
projection modules retain zero adapter imports. Combines declarative onboarding presets
and ``catalogs/secrets.json`` with ``GenericCatalogModelAdapter`` and ``SecretResolver``
implementations to provide plain-English setup walkthroughs and redacted readiness checks.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.contracts import (
    REDACTED_SECRET_PLACEHOLDER,
    SecretResolver,
    build_guided_secret_ref,
    validate_secret_ref_setup,
)
from adapters.transport import GenericCatalogModelAdapter


def _index_secrets_by_id(
    secrets_catalog: Mapping[str, Any] | None,
) -> dict[str, Mapping[str, Any]]:
    """Index secret-store adapters from ``catalogs/secrets.json`` by ``id``."""
    if not isinstance(secrets_catalog, Mapping):
        return {}
    raw_adapters = secrets_catalog.get("adapters", [])
    if not isinstance(raw_adapters, list):
        return {}
    return {
        str(entry["id"]).strip(): entry
        for entry in raw_adapters
        if isinstance(entry, Mapping) and isinstance(entry.get("id"), str) and entry["id"].strip()
    }


def build_non_technical_onboarding_guide(
    preset: Mapping[str, Any],
    *,
    secrets_catalog: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Format a clear, plain-English onboarding guide for a catalog preset."""
    questions: list[dict[str, Any]] = []
    for spec in preset.get("required_user_inputs", []):
        if not isinstance(spec, Mapping):
            continue
        questions.append(
            {
                "field_name": str(spec.get("field_name", "")),
                "label": str(spec.get("label", "")),
                "hint": str(spec.get("prompt_hint", "")),
                "example": str(spec.get("example", "")),
                "required": bool(spec.get("required", True)),
            }
        )

    secret_options: list[dict[str, Any]] = []
    if preset.get("requires_secret_ref"):
        for adapter_id, entry in sorted(_index_secrets_by_id(secrets_catalog).items()):
            guidance = entry.get("onboarding_guidance", {})
            secret_options.append(
                {
                    "adapter_id": adapter_id,
                    "storage_boundary": (
                        str(guidance.get("storage_boundary", "external_vault"))
                        if isinstance(guidance, Mapping)
                        else "external_vault"
                    ),
                    "ref_template": (
                        str(guidance.get("ref_template", f"secret://{adapter_id}/<scope>/<key>"))
                        if isinstance(guidance, Mapping)
                        else f"secret://{adapter_id}/<scope>/<key>"
                    ),
                    "setup_steps": (
                        list(guidance.get("setup_steps", []))
                        if isinstance(guidance, Mapping)
                        and isinstance(guidance.get("setup_steps"), list)
                        else []
                    ),
                }
            )

    return {
        "preset_id": str(preset.get("preset_id", "")),
        "title": str(preset.get("title", "")),
        "summary": str(preset.get("summary", "")),
        "target_catalog": str(preset.get("target_catalog", "")),
        "verification_profile_id": str(preset.get("verification_profile_id", "")),
        "steps": [str(step) for step in preset.get("plain_english_steps", [])],
        "questions": questions,
        "secret_store_options": secret_options,
        "safety_guarantees": [
            "Raw API keys and credentials remain strictly in your chosen external store outside Git.",
            "Every candidate entry starts as planned and passes deterministic schema and redaction checks.",
        ],
    }


def verify_guided_secret_onboarding(  # noqa: PLR0913
    *,
    adapter_id: str,
    scope: str,
    key_name: str,
    secrets_catalog: Mapping[str, Any],
    secret_resolver: SecretResolver | None = None,
    environment: str = "local",
    probe_resolve: bool = False,
) -> dict[str, Any]:
    """Build and verify a logical ``secret://`` reference with redacted plain-English guidance."""
    try:
        secret_ref = build_guided_secret_ref(
            adapter_id,
            scope,
            key_name,
            secrets_catalog=secrets_catalog,
        )
    except ValueError:
        return {
            "ready": False,
            "resolved": False,
            "secret_ref": REDACTED_SECRET_PLACEHOLDER,
            "adapter_id": None,
            "environment": environment,
            "expected_env_var": None,
            "setup_steps": [],
            "errors": [
                "invalid secret reference components; supply a cataloged adapter_id from "
                "catalogs/secrets.json with alphanumeric scope and key_name labels outside raw keys"
            ],
            "guidance": (
                "Choose a backend from catalogs/secrets.json and supply short logical names "
                "for scope and key_name while keeping raw credentials outside Git."
            ),
        }

    result = validate_secret_ref_setup(
        secret_ref,
        secrets_catalog=secrets_catalog,
        secret_resolver=secret_resolver,
        environment=environment,
        probe_resolve=probe_resolve,
    )
    env_var_hint: str | None = None
    env_fn = getattr(secret_resolver, "expected_env_var", None)
    if callable(env_fn):
        try:
            env_var_hint = str(env_fn(secret_ref))
        except ValueError:
            env_var_hint = None

    return {
        "ready": result.ready,
        "resolved": result.resolved,
        "secret_ref": result.secret_ref,
        "adapter_id": result.adapter_id,
        "environment": result.environment,
        "expected_env_var": env_var_hint,
        "setup_steps": list(result.setup_steps),
        "errors": list(result.errors),
        "guidance": result.guidance,
    }


def verify_guided_model_onboarding(  # noqa: PLR0913
    model_entry: Mapping[str, Any],
    *,
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    secrets_catalog: Mapping[str, Any],
    secret_resolver: SecretResolver | None = None,
    environment: str = "local",
    probe_secret: bool = False,
) -> dict[str, Any]:
    """Verify edge transport and external secret readiness for a guided model slot."""
    adapter = GenericCatalogModelAdapter.for_catalog_models(models_catalog)
    return adapter.check_slot_onboarding_readiness(
        model_entry,
        secret_resolver=secret_resolver,
        secrets_catalog=secrets_catalog,
        environment=environment,
        probe_secret=probe_secret,
    )
