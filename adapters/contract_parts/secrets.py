"""Catalog-driven secret resolver registry and ephemeral environment resolver."""

from __future__ import annotations

import os
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any

from .namespace import live_contract
from .types import (
    _ENV_TOKEN_SANITIZE_RE,
    DEFAULT_ENV_SECRET_PREFIX,
    SecretResolver,
    SecretValue,
    _optional_clean_str,
)


class SecretResolverRegistry:
    """Catalog-driven registry dispatching ``secret://`` URIs across selectable secret backends.

    Allows callers to register multiple ``SecretResolver`` implementations (for example
    ``os_keyring``, ``bitwarden``, ``openbao``, ``infisical``) and optionally validate
    allowed environments against ``catalogs/secrets.json`` with zero hardcoded backend choice.
    """

    def __init__(
        self,
        resolvers: Sequence[SecretResolver] = (),
        *,
        secrets_catalog: Mapping[str, Any] | None = None,
    ) -> None:
        self._resolvers: dict[str, SecretResolver] = {}
        self._catalog_entries: dict[str, Mapping[str, Any]] = {}
        if isinstance(secrets_catalog, Mapping):
            raw_adapters = secrets_catalog.get("adapters", [])
            if isinstance(raw_adapters, list):
                for entry in raw_adapters:
                    if isinstance(entry, Mapping):
                        adapter_id = _optional_clean_str(entry.get("id"))
                        if adapter_id is not None:
                            self._catalog_entries[adapter_id] = entry
        for resolver in resolvers:
            self.register(resolver)

    def register(self, resolver: SecretResolver) -> None:
        """Register one ``SecretResolver`` keyed by its cataloged ``adapter_id``."""
        adapter_id = resolver.adapter_id.strip()
        if not adapter_id:
            raise ValueError("secret resolver requires a non-blank adapter_id")
        self._resolvers[adapter_id] = resolver

    @property
    def adapter_id(self) -> str:
        """Registry identifier satisfying the ``SecretResolver`` protocol."""
        return "registry"

    @property
    def registered_adapter_ids(self) -> tuple[str, ...]:
        """Return sorted cataloged secret-store adapter identifiers currently registered."""
        return tuple(sorted(self._resolvers))

    def get_resolver(self, adapter_id: str) -> SecretResolver | None:
        """Return the registered ``SecretResolver`` for ``adapter_id`` or None when absent."""
        return self._resolvers.get(adapter_id.strip())

    def supports_environment(self, environment: str) -> bool:
        """Return True when at least one registered resolver supports ``environment``."""
        return any(
            self._environment_allowed(adapter_id, resolver, environment)
            for adapter_id, resolver in self._resolvers.items()
        )

    def _environment_allowed(
        self,
        adapter_id: str,
        resolver: SecretResolver,
        environment: str,
    ) -> bool:
        """Check both resolver support and optional ``catalogs/secrets.json`` constraints."""
        if not resolver.supports_environment(environment):
            return False
        catalog_entry = self._catalog_entries.get(adapter_id)
        if catalog_entry is None:
            return True
        allowed = catalog_entry.get("allowed_environments")
        if isinstance(allowed, list) and allowed:
            return environment in allowed
        return True

    def check_secret_ref(self, secret_ref: str, *, environment: str = "local") -> str | None:
        """Return a diagnostic string when ``secret_ref`` lacks an eligible backend, else None."""
        try:
            parsed = live_contract("parse_secret_ref")(secret_ref)
        except ValueError as exc:
            return str(exc)
        if self._catalog_entries and parsed.adapter_id not in self._catalog_entries:
            return f"secret adapter {parsed.adapter_id!r} absent from catalogs/secrets.json"
        resolver = self._resolvers.get(parsed.adapter_id)
        if resolver is None:
            return (
                f"secret backend {parsed.adapter_id!r} is unconfigured "
                f"(available: {list(self.registered_adapter_ids)})"
            )
        if not self._environment_allowed(parsed.adapter_id, resolver, environment):
            return f"secret backend {parsed.adapter_id!r} excludes environment {environment!r}"
        return None

    def resolve(self, secret_ref: str, *, environment: str = "local") -> SecretValue:
        """Dispatch a validated ``secret://`` URI to its matching registered backend."""
        issue = self.check_secret_ref(secret_ref, environment=environment)
        if issue is not None:
            raise PermissionError(issue)
        parsed = live_contract("parse_secret_ref")(secret_ref)
        return self._resolvers[parsed.adapter_id].resolve(
            parsed.raw_ref,
            environment=environment,
        )


def _index_secret_catalog_entries(
    secrets_catalog: Mapping[str, Any] | None,
) -> dict[str, Mapping[str, Any]]:
    """Index ``catalogs/secrets.json`` adapter entries by ``id``."""
    if not isinstance(secrets_catalog, Mapping):
        return {}
    raw_adapters = secrets_catalog.get("adapters", [])
    if not isinstance(raw_adapters, list):
        return {}
    indexed: dict[str, Mapping[str, Any]] = {}
    for entry in raw_adapters:
        if isinstance(entry, Mapping):
            adapter_id = _optional_clean_str(entry.get("id"))
            if adapter_id is not None:
                indexed[adapter_id] = entry
    return indexed


class EnvSecretResolver:
    """Ephemeral process-environment ``SecretResolver`` keeping raw keys strictly outside Git.

    Maps ``secret://<adapter_id>/<scope>/<key_name>`` deterministically to
    ``<env_prefix><SCOPE>_<KEY_NAME>`` using an injectable ``env_getter`` so callers
    can verify guided setup and resolve credentials at the outbound adapter edge.
    """

    def __init__(
        self,
        *,
        adapter_id: str = "local_env",
        env_prefix: str = DEFAULT_ENV_SECRET_PREFIX,
        allowed_environments: Collection[str] = ("local", "cloud_computer", "github"),
        env_getter: Callable[[str], str | None] | None = None,
    ) -> None:
        cleaned = adapter_id.strip()
        if not cleaned:
            raise ValueError("adapter_id must be a non-blank string")
        self._adapter_id = cleaned
        self._env_prefix = env_prefix.strip() or DEFAULT_ENV_SECRET_PREFIX
        self._allowed_environments = frozenset(
            str(item).strip() for item in allowed_environments if str(item).strip()
        )
        self._env_getter: Callable[[str], str | None] = (
            os.environ.get if env_getter is None else env_getter
        )

    @property
    def adapter_id(self) -> str:
        """Cataloged secret adapter identifier (default ``local_env``)."""
        return self._adapter_id

    def supports_environment(self, environment: str) -> bool:
        """Return True when ``environment`` is authorized for this environment resolver."""
        return environment.strip() in self._allowed_environments

    def expected_env_var(self, secret_ref: str) -> str:
        """Return the canonical uppercase environment variable name for ``secret_ref``."""
        parsed = live_contract("parse_secret_ref")(secret_ref)
        scope_tok = _ENV_TOKEN_SANITIZE_RE.sub("_", parsed.scope).strip("_").upper()
        key_tok = _ENV_TOKEN_SANITIZE_RE.sub("_", parsed.key_name).strip("_").upper()
        return f"{self._env_prefix}{scope_tok}_{key_tok}"

    def resolve(self, secret_ref: str, *, environment: str = "local") -> SecretValue:
        """Resolve ``secret_ref`` from ephemeral process environment into a redacting wrapper."""
        parsed = live_contract("parse_secret_ref")(secret_ref)
        if parsed.adapter_id != self._adapter_id:
            raise PermissionError(
                f"secret_ref adapter {parsed.adapter_id!r} differs from resolver "
                f"{self._adapter_id!r}"
            )
        if not self.supports_environment(environment):
            raise PermissionError(
                f"secret resolver {self._adapter_id!r} excludes environment {environment!r}"
            )
        env_var = self.expected_env_var(parsed.raw_ref)
        raw_val = self._env_getter(env_var)
        if not isinstance(raw_val, str) or not raw_val.strip():
            raise KeyError(
                f"ephemeral environment variable {env_var!r} is unset for {parsed.raw_ref}"
            )
        return SecretValue(raw_val.strip(), ref=parsed.raw_ref)
