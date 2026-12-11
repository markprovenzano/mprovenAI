"""Call-time lookup of public ``adapters.transport`` bindings.

Moved helpers resolve sibling public callables and urllib seams through this
function so a ``unittest.mock.patch`` on ``adapters.transport.<name>`` still
takes effect.
"""

from __future__ import annotations

from typing import Any


def live_transport(name: str) -> Any:
    """Return the current ``adapters.transport`` attribute named ``name``."""
    from adapters import transport  # noqa: PLC0415

    return getattr(transport, name)
