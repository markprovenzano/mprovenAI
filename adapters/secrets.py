"""Isolated multi-backend secret-store resolvers outside ``src/mprovenAI/``.

Provides concrete stdlib-only ``SecretResolver`` implementations for:
- ``BitwardenSecretResolver`` (preferred user-owned vault via ``bw`` CLI),
- ``OsKeyringSecretResolver`` (fast-path desktop keychain via optional ``keyring``),
- ``build_default_secret_resolver_registry`` (combining Bitwarden, OS keyring, and
  ``EnvSecretResolver`` governed declaratively by ``catalogs/secrets.json``), and
- ``list_secret_backend_options`` (sorting selectable backends purely from catalog metadata).

Raw credential values stay strictly wrapped inside ``SecretValue`` and remain absent
from exceptions, diagnostics, logs, Git, and core modules.

Focused helpers live under ``adapters/secret_parts`` and stay re-exported here.
"""

from __future__ import annotations

import importlib
import json
import os
import shutil
import subprocess
import sys as _sys

from adapters.contracts import (
    EnvSecretResolver,
    SecretResolver,
    SecretResolverRegistry,
    SecretValue,
    load_onboarding_profiles_map,
    parse_secret_ref,
)
from adapters.secret_parts import (
    DEFAULT_BITWARDEN_ITEM_PREFIX,
    DEFAULT_BITWARDEN_TIMEOUT_SECONDS,
    DEFAULT_KEYRING_SERVICE_PREFIX,
    BitwardenCommandResult,
    BitwardenCommandRunner,
    BitwardenSecretResolver,
    KeyringGetter,
    OsKeyringSecretResolver,
    build_default_secret_resolver_registry,
    list_secret_backend_options,
    offer_bitwarden_unlock,
)
from adapters.secret_parts.namespace import bind_secrets_facade as _bind_secrets_facade

__all__ = [
    "DEFAULT_BITWARDEN_ITEM_PREFIX",
    "DEFAULT_BITWARDEN_TIMEOUT_SECONDS",
    "DEFAULT_KEYRING_SERVICE_PREFIX",
    "BitwardenCommandResult",
    "BitwardenCommandRunner",
    "BitwardenSecretResolver",
    "EnvSecretResolver",
    "KeyringGetter",
    "OsKeyringSecretResolver",
    "SecretResolver",
    "SecretResolverRegistry",
    "SecretValue",
    "build_default_secret_resolver_registry",
    "importlib",
    "json",
    "list_secret_backend_options",
    "load_onboarding_profiles_map",
    "offer_bitwarden_unlock",
    "os",
    "parse_secret_ref",
    "shutil",
    "subprocess",
]

_bind_secrets_facade(_sys.modules[__name__])
