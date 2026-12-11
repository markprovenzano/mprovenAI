"""Call-time lookup of public ``adapters.model_check`` bindings.

Moved helpers resolve sibling public callables through this function so a
``unittest.mock.patch`` on ``adapters.model_check.<name>`` still takes effect.
"""

from __future__ import annotations

from typing import Any


def live_model_check(name: str) -> Any:
    """Return the current ``adapters.model_check`` attribute named ``name``."""
    from adapters import model_check  # noqa: PLC0415

    return getattr(model_check, name)
