"""Focused secret-store helpers re-exported by ``adapters.secrets``."""

from .bitwarden import BitwardenCommandResult, BitwardenCommandRunner, BitwardenSecretResolver
from .constants import (
    DEFAULT_BITWARDEN_ITEM_PREFIX,
    DEFAULT_BITWARDEN_TIMEOUT_SECONDS,
    DEFAULT_KEYRING_SERVICE_PREFIX,
)
from .keyring import KeyringGetter, OsKeyringSecretResolver
from .namespace import register_secret_default as _register_secret_default
from .registry import build_default_secret_resolver_registry, list_secret_backend_options
from .unlock_prompt import offer_bitwarden_unlock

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
    "offer_bitwarden_unlock",
]

for _name, _obj in (
    ("BitwardenSecretResolver", BitwardenSecretResolver),
    ("OsKeyringSecretResolver", OsKeyringSecretResolver),
):
    _register_secret_default(_name, _obj)
