"""OS keyring secret resolver with a lazy optional ``keyring`` import."""

from __future__ import annotations

from collections.abc import Callable, Collection
from typing import Any

from adapters.contracts import SecretValue

from .constants import DEFAULT_KEYRING_SERVICE_PREFIX
from .namespace import live_secret

KeyringGetter = Callable[[str, str], str | None]


class OsKeyringSecretResolver:
    """Fast-path local ``SecretResolver`` backed by the OS keychain via optional ``keyring``.

    Maps ``secret://os_keyring/<scope>/<key_name>`` deterministically to
    ``service="<service_prefix>:<scope>"`` and ``account="<key_name>"``. Imports
    ``keyring`` lazily so core dependencies remain stdlib-only, and accepts an
    injectable ``keyring_getter`` for deterministic testing.
    """

    def __init__(  # noqa: PLR0913
        self,
        *,
        adapter_id: str = "os_keyring",
        service_prefix: str = DEFAULT_KEYRING_SERVICE_PREFIX,
        allowed_environments: Collection[str] = ("local",),
        keyring_getter: KeyringGetter | None = None,
        module_loader: Callable[[str], Any] | None = None,
    ) -> None:
        cleaned = adapter_id.strip()
        if not cleaned:
            raise ValueError("adapter_id must be a non-blank string")
        self._adapter_id = cleaned
        self._service_prefix = service_prefix.strip() or DEFAULT_KEYRING_SERVICE_PREFIX
        self._allowed_environments = frozenset(
            str(item).strip() for item in allowed_environments if str(item).strip()
        )
        self._keyring_getter = keyring_getter
        self._module_loader: Callable[[str], Any] = (
            (lambda name: live_secret("importlib").import_module(name))
            if module_loader is None
            else module_loader
        )

    @property
    def adapter_id(self) -> str:
        """Cataloged secret adapter identifier (default ``os_keyring``)."""
        return self._adapter_id

    def supports_environment(self, environment: str) -> bool:
        """Return True when ``environment`` is authorized for OS keyring resolution."""
        return environment.strip() in self._allowed_environments

    def expected_service_and_account(self, secret_ref: str) -> tuple[str, str]:
        """Return ``(service_name, account_name)`` for ``secret_ref``."""
        parsed = live_secret("parse_secret_ref")(secret_ref)
        return f"{self._service_prefix}:{parsed.scope}", parsed.key_name

    def _load_keyring_module(self) -> Any:
        """Lazily load the optional ``keyring`` package or raise ``OSError``."""
        try:
            return self._module_loader("keyring")
        except ModuleNotFoundError as exc:
            raise OSError(
                "Python 'keyring' package is absent; install via 'pip install keyring' or "
                "use bitwarden or local_env from catalogs/secrets.json"
            ) from exc

    def check_backend_readiness(self) -> dict[str, Any]:
        """Check whether OS keyring support is available without reading raw credentials."""
        if self._keyring_getter is not None:
            return {
                "adapter_id": self._adapter_id,
                "available": True,
                "backend": "injected_keyring_getter",
                "guidance": "OS keyring resolver is configured and ready for secret://os_keyring.",
            }
        try:
            mod = self._load_keyring_module()
            get_kr = getattr(mod, "get_keyring", None)
            backend_name = type(get_kr()).__name__ if callable(get_kr) else "keyring"
        except (OSError, RuntimeError) as exc:
            return {
                "adapter_id": self._adapter_id,
                "available": False,
                "backend": None,
                "guidance": str(exc),
            }
        return {
            "adapter_id": self._adapter_id,
            "available": True,
            "backend": backend_name,
            "guidance": (
                f"OS keyring backend ({backend_name}) is ready. Save entries outside Git via "
                "'python -m keyring set mprovenAI:<scope> <key_name>'."
            ),
        }

    def resolve(self, secret_ref: str, *, environment: str = "local") -> SecretValue:
        """Resolve ``secret://os_keyring/<scope>/<key_name>`` into a redacting ``SecretValue``."""
        parsed = live_secret("parse_secret_ref")(secret_ref)
        if parsed.adapter_id != self._adapter_id:
            raise PermissionError(
                f"secret_ref adapter {parsed.adapter_id!r} differs from resolver "
                f"{self._adapter_id!r}"
            )
        if not self.supports_environment(environment):
            raise PermissionError(
                f"secret resolver {self._adapter_id!r} excludes environment {environment!r}"
            )
        service, account = self.expected_service_and_account(parsed.raw_ref)
        if self._keyring_getter is not None:
            raw_val = self._keyring_getter(service, account)
        else:
            mod = self._load_keyring_module()
            get_pw = getattr(mod, "get_password", None)
            if not callable(get_pw):
                raise OSError("keyring module missing get_password callable")
            raw_val = get_pw(service, account)
        if not isinstance(raw_val, str) or not raw_val.strip():
            raise KeyError(
                f"OS keyring entry ({service!r}, {account!r}) is unset for {parsed.raw_ref}"
            )
        return SecretValue(raw_val.strip(), ref=parsed.raw_ref)
