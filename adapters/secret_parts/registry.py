"""Catalog-ordered secret backend options and the default resolver registry."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.contracts import SecretResolver, SecretResolverRegistry

from .constants import _MAX_PREFERENCE_RANK
from .namespace import live_secret


def _catalog_preference_rank(entry: Mapping[str, Any]) -> int:
    """Return catalog-declared ``preference_rank`` or a fallback rank."""
    raw = entry.get("preference_rank")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return raw
    return _MAX_PREFERENCE_RANK


def _registered_ids_from_resolver(secret_resolver: SecretResolver | None) -> set[str]:
    """Return adapter IDs currently registered on ``secret_resolver``."""
    if secret_resolver is None:
        return set()
    reg_ids = getattr(secret_resolver, "registered_adapter_ids", None)
    if isinstance(reg_ids, Sequence) and not isinstance(reg_ids, str | bytes):
        return {str(item).strip() for item in reg_ids if str(item).strip()}
    return {secret_resolver.adapter_id}


def list_secret_backend_options(
    secrets_catalog: Mapping[str, Any] | None,
    *,
    environment: str = "local",
    secret_resolver: SecretResolver | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return catalog-ordered secret backend options combining ``secrets.json`` and profiles."""
    if not isinstance(secrets_catalog, Mapping):
        return []
    raw_adapters = secrets_catalog.get("adapters", [])
    if not isinstance(raw_adapters, list):
        return []

    registered = _registered_ids_from_resolver(secret_resolver)
    profiles = live_secret("load_onboarding_profiles_map")(onboarding_profiles)
    entries = [item for item in raw_adapters if isinstance(item, Mapping) and item.get("id")]
    ordered = sorted(entries, key=lambda item: (_catalog_preference_rank(item), str(item["id"])))

    options: list[dict[str, Any]] = []
    for entry in ordered:
        adapter_id = str(entry["id"]).strip()
        inline_guidance = entry.get("onboarding_guidance")
        guidance: Mapping[str, Any] = (
            inline_guidance
            if isinstance(inline_guidance, Mapping)
            else profiles.get(("secrets.json", adapter_id), {})
        )
        allowed_envs = entry.get("allowed_environments", [])
        env_ok = (
            not isinstance(allowed_envs, list) or not allowed_envs or environment in allowed_envs
        )
        options.append(
            {
                "adapter_id": adapter_id,
                "status": str(entry.get("status", "planned")),
                "preference_rank": _catalog_preference_rank(entry),
                "recommended_tier": str(entry.get("recommended_tier", "fallback")),
                "recommended_use_case": str(
                    entry.get("recommended_use_case") or entry.get("description") or ""
                ),
                "storage_boundary": str(guidance.get("storage_boundary", "external_vault")),
                "ref_template": str(
                    guidance.get("ref_template", f"secret://{adapter_id}/<scope>/<key_name>")
                ),
                "setup_steps": (
                    list(guidance.get("setup_steps", []))
                    if isinstance(guidance.get("setup_steps"), list)
                    else []
                ),
                "verification_command_hint": guidance.get("verification_command_hint"),
                "environment_allowed": env_ok,
                "resolver_registered": adapter_id in registered,
            }
        )
    return options


def build_default_secret_resolver_registry(  # noqa: PLR0913
    *,
    secrets_catalog: Mapping[str, Any] | None = None,
    bitwarden_resolver: SecretResolver | None = None,
    os_keyring_resolver: SecretResolver | None = None,
    env_resolver: SecretResolver | None = None,
    extra_resolvers: Sequence[SecretResolver] = (),
) -> SecretResolverRegistry:
    """Build a multi-backend ``SecretResolverRegistry`` governed by ``catalogs/secrets.json``.

    Registers Bitwarden (preferred vault), OS keyring (desktop fast path), ephemeral
    ``local_env`` (shell/CI fast path), plus any additional caller-supplied backends
    (such as OpenBao or Infisical) with zero hardcoded single-backend lock-in.
    """
    bitwarden_cls = live_secret("BitwardenSecretResolver")
    keyring_cls = live_secret("OsKeyringSecretResolver")
    env_cls = live_secret("EnvSecretResolver")
    registry_cls = live_secret("SecretResolverRegistry")
    resolvers: list[SecretResolver] = [
        bitwarden_resolver if bitwarden_resolver is not None else bitwarden_cls(),
        os_keyring_resolver if os_keyring_resolver is not None else keyring_cls(),
        env_resolver if env_resolver is not None else env_cls(),
        *extra_resolvers,
    ]
    return registry_cls(resolvers, secrets_catalog=secrets_catalog)
