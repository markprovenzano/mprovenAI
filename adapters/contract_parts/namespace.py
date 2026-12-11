"""Call-time lookup of public ``adapters.contracts`` bindings.

Moved helpers resolve sibling public callables through this function so a
``unittest.mock.patch`` on ``adapters.contracts.<name>`` still takes effect.
"""

from __future__ import annotations

from typing import Any


def live_contract(name: str) -> Any:
    """Return the current ``adapters.contracts`` attribute named ``name``."""
    from adapters import contracts  # noqa: PLC0415

    return getattr(contracts, name)
