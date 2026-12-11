"""Focused secret-store helpers re-exported by ``adapters.secrets``."""

from .bitwarden import BitwardenCommandResult, BitwardenCommandRunner, BitwardenSecretResolver
from .constants import (
    DEFAULT_BITWARDEN_ITEM_PREFIX,
    DEFAULT_BITWARDEN_TIMEOUT_SECONDS,
    DEFAULT_KEYRING_SERVICE_PREFIX,
)
from .keyring import KeyringGetter, OsKeyringSecretResolver
from .registry import build_default_secret_resolver_registry, list_secret_backend_options

__all__ = [
    "DEFAULT_BITWARDEN_ITEM_PREFIX",
    "DEFAULT_BITWARDEN_TIMEOUT_SECONDS",
    "DEFAULT_KEYRING_SERVICE_PREFIX",
    "BitwardenCommandResult",
    "BitwardenCommandRunner",
    "BitwardenSecretResolver",
    "KeyringGetter",
    "OsKeyringSecretResolver",
    "build_default_secret_resolver_registry",
    "list_secret_backend_options",
]
