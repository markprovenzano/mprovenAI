"""Load the active catalog AIMD pacing policy from ``catalogs/resilience.json``."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adapters.contract_parts.http_headers import clear_rate_limit_header_pattern_cache

DEFAULT_RESILIENCE_CATALOG_PATH = Path("catalogs/resilience.json")
_REPO_ROOT = Path(__file__).resolve().parents[2]


def _default_aimd_int(key: str) -> int:
    doc = json.loads((_REPO_ROOT / DEFAULT_RESILIENCE_CATALOG_PATH).read_text(encoding="utf-8"))
    for entry in doc.get("resilience", ()):
        if (
            isinstance(entry, Mapping)
            and str(entry.get("status") or "") == "active"
            and isinstance(gov := entry.get("aimd_governor"), Mapping)
            and isinstance(gov.get(key), int)
        ):
            return max(1, int(gov[key]))
    raise ValueError(f"missing declarative aimd_governor.{key} in catalogs/resilience.json")


@dataclass(frozen=True)
class AimdPolicy:
    """Catalog bounds for additive-increase, multiplicative-decrease concurrency and trickle."""

    additive_increase_step: int
    multiplicative_decrease_factor: float
    min_concurrency: int
    max_concurrency: int
    default_cooldown_seconds: int
    header_name_patterns: tuple[str, ...]
    pacing_mode: str = "aimd_adaptive"
    sweep_cooldown_skip_seconds: float = 5.0
    daily_quota_cooldown_seconds: float = 3600.0
    daily_quota_max_cooldown_seconds: float = 21600.0
    repeated_429_max_cooldown_seconds: float = 1800.0
    repeated_429_min_step_seconds: float = 30.0
    repeated_pressure_threshold: int = field(
        default_factory=lambda: _default_aimd_int("repeated_pressure_threshold")
    )
    degraded_model_cooldown_seconds: float = 86400.0
    tight_rpm_threshold: int = field(
        default_factory=lambda: _default_aimd_int("tight_rpm_threshold")
    )
    tight_daily_request_threshold: int = field(
        default_factory=lambda: _default_aimd_int("tight_daily_request_threshold")
    )
    rpm_per_concurrency_unit: int = 30
    low_headroom_ratio: float = 0.25
    max_trickle_interval_seconds: float = 15.0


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


def _nonneg_float(raw: Mapping[str, Any], key: str, default: float) -> float:
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float) or float(value) < 0:
        return default
    return float(value)


def _pos_int_default(raw: Mapping[str, Any], key: str, default: int) -> int:
    parsed = _positive_int(raw.get(key))
    return parsed if parsed is not None else default


def _unit_ratio(raw: Mapping[str, Any], key: str, default: float) -> float:
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    ratio = float(value)
    return ratio if 0.0 <= ratio <= 1.0 else default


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
        sweep_cooldown_skip_seconds=_nonneg_float(raw, "sweep_cooldown_skip_seconds", 5.0),
        daily_quota_cooldown_seconds=_nonneg_float(raw, "daily_quota_cooldown_seconds", 3600.0),
        daily_quota_max_cooldown_seconds=_nonneg_float(
            raw, "daily_quota_max_cooldown_seconds", 21600.0
        ),
        repeated_429_max_cooldown_seconds=_nonneg_float(
            raw, "repeated_429_max_cooldown_seconds", 1800.0
        ),
        repeated_429_min_step_seconds=_nonneg_float(raw, "repeated_429_min_step_seconds", 30.0),
        repeated_pressure_threshold=_pos_int_default(
            raw, "repeated_pressure_threshold", _default_aimd_int("repeated_pressure_threshold")
        ),
        degraded_model_cooldown_seconds=_nonneg_float(
            raw, "degraded_model_cooldown_seconds", 86400.0
        ),
        tight_rpm_threshold=_pos_int_default(
            raw, "tight_rpm_threshold", _default_aimd_int("tight_rpm_threshold")
        ),
        tight_daily_request_threshold=_pos_int_default(
            raw, "tight_daily_request_threshold", _default_aimd_int("tight_daily_request_threshold")
        ),
        rpm_per_concurrency_unit=_pos_int_default(raw, "rpm_per_concurrency_unit", 30),
        low_headroom_ratio=_unit_ratio(raw, "low_headroom_ratio", 0.25),
        max_trickle_interval_seconds=_nonneg_float(raw, "max_trickle_interval_seconds", 15.0),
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
    clear_rate_limit_header_pattern_cache()
