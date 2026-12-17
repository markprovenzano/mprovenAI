"""Pluggable observation hook for external routers behind ``adapters/``."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

from mprovenAI.harness.runtime_policy import redact_payload_values


class QuotaObservationHook(Protocol):
    """External routers implement this hook to receive redacted quota observations."""

    def publish_quota_observation(self, observation: Mapping[str, Any]) -> None:
        """Accept one redacted quota observation."""
        ...


_hooks: list[QuotaObservationHook] = []


def register_quota_observation_hook(hook: QuotaObservationHook) -> None:
    """Register ``hook`` so later observations are published to it."""
    _hooks.append(hook)


def clear_quota_observation_hooks() -> None:
    """Remove registered observation hooks. Intended for isolated tests."""
    _hooks.clear()


def publish_quota_observation(observation: Mapping[str, Any]) -> None:
    """Publish a redacted copy of ``observation`` to every registered hook."""
    redacted = redact_payload_values(dict(observation), redact_pii=True)
    for hook in tuple(_hooks):
        hook.publish_quota_observation(redacted)
