"""Call-time lookup of public ``adapters.onboarding`` bindings.

Moved helpers resolve sibling public callables through this function so a
``unittest.mock.patch`` on ``adapters.onboarding.<name>`` still takes effect.
"""

from __future__ import annotations

from typing import Any


def live_onboarding(name: str) -> Any:
    """Return the current ``adapters.onboarding`` attribute named ``name``."""
    from adapters import onboarding  # noqa: PLC0415

    return getattr(onboarding, name)
