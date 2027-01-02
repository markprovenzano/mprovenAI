"""Call-time lookup of public ``adapters.transport`` bindings via dependency inversion.

``adapters/transport.py`` registers its module namespace via ``bind_transport_facade`` on
import so ``unittest.mock.patch("adapters.transport.<name>")`` takes effect without
creating a ``transport_parts -> transport`` import cycle.
"""

from __future__ import annotations

from typing import Any
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

from adapters.contracts import parse_secret_ref, validate_secret_ref_setup


class _TransportFacadeState:
    module: Any = None
    defaults: dict[str, Any] = {
        "parse_secret_ref": parse_secret_ref,
        "urllib_error": urllib_error,
        "urllib_parse": urllib_parse,
        "urllib_request": urllib_request,
        "validate_secret_ref_setup": validate_secret_ref_setup,
    }


def bind_transport_facade(module: Any) -> None:
    """Register the public ``adapters.transport`` module for call-time patch lookup."""
    _TransportFacadeState.module = module


def register_transport_default(name: str, value: Any) -> None:
    """Register a direct fallback binding for standalone submodule imports."""
    _TransportFacadeState.defaults[name] = value


def live_transport(name: str) -> Any:
    """Return the current ``adapters.transport`` attribute named ``name``."""
    mod = _TransportFacadeState.module
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    if name in _TransportFacadeState.defaults:
        return _TransportFacadeState.defaults[name]
    raise AttributeError(f"adapters.transport binding {name!r} is unavailable")
