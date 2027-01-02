"""Call-time lookup of public ``adapters.contracts`` bindings via dependency inversion.

``adapters/contracts.py`` registers its module namespace via ``bind_contracts_facade`` on
import so ``unittest.mock.patch("adapters.contracts.<name>")`` takes effect without
creating a ``contract_parts -> contracts`` import cycle.
"""

from __future__ import annotations

from typing import Any


class _ContractsFacadeState:
    module: Any = None
    defaults: dict[str, Any] = {}


def bind_contracts_facade(module: Any) -> None:
    """Register the public ``adapters.contracts`` module for call-time patch lookup."""
    _ContractsFacadeState.module = module


def register_contract_default(name: str, value: Any) -> None:
    """Register a direct fallback binding for standalone submodule imports."""
    _ContractsFacadeState.defaults[name] = value


def live_contract(name: str) -> Any:
    """Return the current ``adapters.contracts`` attribute named ``name``."""
    mod = _ContractsFacadeState.module
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    if name in _ContractsFacadeState.defaults:
        return _ContractsFacadeState.defaults[name]
    raise AttributeError(f"adapters.contracts binding {name!r} is unavailable")
