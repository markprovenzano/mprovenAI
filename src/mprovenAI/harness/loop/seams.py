"""Call-time facade lookups so patches on ``mprovenAI.harness.harness`` stay in effect."""

from collections.abc import Mapping
from typing import Any

from mprovenAI.harness.loop.context import StepHandler


def patched_init_handler() -> StepHandler:
    """Return the facade init handler, including an active unittest patch."""
    from mprovenAI.harness import harness as facade  # noqa: PLC0415

    handler: StepHandler = facade.init_handler
    return handler


def render_projected_prompt(projected: Mapping[str, Any]) -> str:
    """Render a projected prompt via the facade, including an active unittest patch."""
    from mprovenAI.harness import harness as facade  # noqa: PLC0415

    rendered: str = facade.render_projected_prompt(projected)
    return rendered
