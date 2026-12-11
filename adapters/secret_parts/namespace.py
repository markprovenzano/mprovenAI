"""Call-time lookup of public ``adapters.secrets`` bindings.

Moved helpers resolve sibling public callables through this function so a
``unittest.mock.patch`` on ``adapters.secrets.<name>`` still takes effect.
"""

from __future__ import annotations

from typing import Any


def live_secret(name: str) -> Any:
    """Return the current ``adapters.secrets`` attribute named ``name``."""
    from adapters import secrets  # noqa: PLC0415

    return getattr(secrets, name)
