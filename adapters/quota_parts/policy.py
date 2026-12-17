"""Load the active catalog AIMD pacing policy from ``catalogs/resilience.json``."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_RESILIENCE_CATALOG_PATH = Path("catalogs/resilience.json")


@dataclass(frozen=True)
class AimdPolicy:
    """Catalog bounds for additive-increase, multiplicative-decrease concurrency."""

    additive_increase_step: int
    multiplicative_decrease_factor: float
    min_concurrency: int
    max_concurrency: int
    default_cooldown_seconds: int
    header_name_patterns: tuple[str, ...]
    pacing_mode: str = "aimd_adaptive"


class _PolicyCache:
    """In-process cache for the active resilience AIMD policy."""

    policy: AimdPolicy | None = None
    ready: bool = False


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _cooldown_seconds(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _decrease_factor(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    factor = float(value)
    if factor <= 0 or factor > 1:
        return None
    return factor


def _header_patterns(value: Any) -> tuple[str, ...] | None:
    if not isinstance(value, list) or not value:
        return None
    patterns = tuple(str(item).strip() for item in value if str(item).strip())
    return patterns or None


def policy_from_mapping(raw: Mapping[str, Any]) -> AimdPolicy | None:
    """Build an ``AimdPolicy`` from one resilience ``aimd_governor`` object."""
    step = _positive_int(raw.get("additive_increase_step"))
    factor = _decrease_factor(raw.get("multiplicative_decrease_factor"))
    minimum = _positive_int(raw.get("min_concurrency"))
    maximum = _positive_int(raw.get("max_concurrency"))
    cooldown = _cooldown_seconds(raw.get("default_cooldown_seconds"))
    patterns = _header_patterns(raw.get("header_name_patterns"))
    if (
        step is None
        or factor is None
        or minimum is None
        or maximum is None
        or cooldown is None
        or patterns is None
        or maximum < minimum
    ):
        return None
    return AimdPolicy(
        additive_increase_step=step,
        multiplicative_decrease_factor=factor,
        min_concurrency=minimum,
        max_concurrency=maximum,
        default_cooldown_seconds=cooldown,
        header_name_patterns=patterns,
    )


def policy_from_catalog(catalog: Mapping[str, Any]) -> AimdPolicy | None:
    """Return the first active ``aimd_adaptive`` policy in a resilience catalog."""
    entries = catalog.get("resilience")
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("status") or "") != "active":
            continue
        if str(entry.get("pacing_mode") or "") != "aimd_adaptive":
            continue
        governor = entry.get("aimd_governor")
        if isinstance(governor, Mapping):
            return policy_from_mapping(governor)
    return None


def load_active_aimd_policy(
    path: Path = DEFAULT_RESILIENCE_CATALOG_PATH,
    *,
    use_cache: bool = True,
) -> AimdPolicy | None:
    """Load the active AIMD policy from disk, returning None when it is absent."""
    if use_cache and _PolicyCache.ready and path == DEFAULT_RESILIENCE_CATALOG_PATH:
        return _PolicyCache.policy
    policy: AimdPolicy | None = None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        parsed = None
    if isinstance(parsed, Mapping):
        policy = policy_from_catalog(parsed)
    if use_cache and path == DEFAULT_RESILIENCE_CATALOG_PATH:
        _PolicyCache.policy = policy
        _PolicyCache.ready = True
    return policy


def active_header_patterns() -> tuple[str, ...]:
    """Return header-name patterns from the active AIMD policy."""
    policy = load_active_aimd_policy()
    if policy is None:
        return ()
    return policy.header_name_patterns


def clear_policy_cache() -> None:
    """Drop the in-process resilience policy cache."""
    _PolicyCache.policy = None
    _PolicyCache.ready = False
