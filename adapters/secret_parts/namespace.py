"""Call-time lookup of public ``adapters.secrets`` bindings via dependency inversion.

``adapters/secrets.py`` registers its module namespace via ``bind_secrets_facade`` on
import so ``unittest.mock.patch("adapters.secrets.<name>")`` takes effect without
creating a ``secret_parts -> secrets`` import cycle.
"""

from __future__ import annotations

import importlib
import json
import os
import shutil
import subprocess
from typing import Any

from adapters.contracts import (
    EnvSecretResolver,
    SecretResolverRegistry,
    load_onboarding_profiles_map,
    parse_secret_ref,
)


class _SecretsFacadeState:
    module: Any = None
    defaults: dict[str, Any] = {
        "EnvSecretResolver": EnvSecretResolver,
        "SecretResolverRegistry": SecretResolverRegistry,
        "importlib": importlib,
        "json": json,
        "load_onboarding_profiles_map": load_onboarding_profiles_map,
        "os": os,
        "parse_secret_ref": parse_secret_ref,
        "shutil": shutil,
        "subprocess": subprocess,
    }


def bind_secrets_facade(module: Any) -> None:
    """Register the public ``adapters.secrets`` module for call-time patch lookup."""
    _SecretsFacadeState.module = module


def register_secret_default(name: str, value: Any) -> None:
    """Register a direct fallback binding for standalone submodule imports."""
    _SecretsFacadeState.defaults[name] = value


def live_secret(name: str) -> Any:
    """Return the current ``adapters.secrets`` attribute named ``name``."""
    mod = _SecretsFacadeState.module
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    if name in _SecretsFacadeState.defaults:
        return _SecretsFacadeState.defaults[name]
    raise AttributeError(f"adapters.secrets binding {name!r} is unavailable")
