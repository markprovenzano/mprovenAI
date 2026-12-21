"""Catalog resolution and dataclasses for per-cycle budget and halt guardrails."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import load_catalog_payload

DEFAULT_RESILIENCE_CATALOG_PATH = Path("catalogs/resilience.json")
DEFAULT_HARNESSES_CATALOG_PATH = Path("catalogs/harnesses.json")
DEFAULT_BUDGET_POLICY_ID = "eval_cycle_budget_guardrails"

VALID_HALT_CONDITIONS: frozenset[str] = frozenset(
    {
        "iteration_cap_reached",
        "retry_cap_reached",
        "wall_clock_cap_reached",
        "latency_cap_reached",
        "token_budget_reached",
        "cost_budget_reached",
        "consecutive_failure_cap_reached",
    }
)


@dataclass(frozen=True)
class CycleBudgetConfig:
    """Immutable per-cycle ceilings resolved from catalogs and caller overrides."""

    policy_id: str | None = None
    max_iterations: int | None = None
    max_retries: int | None = None
    max_wall_clock_seconds: float | None = None
    max_latency_ms: int | None = None
    max_total_tokens: int | None = None
    max_cost_usd: float | None = None
    halt_on_consecutive_failures: int | None = None
    halt_conditions: tuple[str, ...] = tuple(sorted(VALID_HALT_CONDITIONS))


@dataclass(frozen=True)
class BudgetCheckResult:
    """Outcome of one deterministic guardrail check ahead of or after a call."""

    allowed: bool
    halt_reason: str | None = None
    halt_detail: str = ""


def _opt_int(value: Any, *, minimum: int = 1) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= minimum else None


def _opt_float(value: Any, *, minimum: float = 0.0, strict_min: bool = False) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    num = float(value)
    return (num if num > minimum else None) if strict_min else (num if num >= minimum else None)


def _load_catalog(supplied: Mapping[str, Any] | None, path: Path) -> Mapping[str, Any]:
    if isinstance(supplied, Mapping):
        return supplied
    loaded, err = load_catalog_payload(path)
    return loaded if err is None and isinstance(loaded, Mapping) else {}


def _find_entry(
    catalog: Mapping[str, Any], collection_key: str, id_field: str, target_id: str
) -> Mapping[str, Any]:
    rows = catalog.get(collection_key)
    if not isinstance(rows, Sequence) or isinstance(rows, str | bytes):
        return {}
    for row in rows:
        if isinstance(row, Mapping) and str(row.get(id_field) or "").strip() == target_id:
            return row
    return {}


def _find_budget_policy(
    resilience_catalog: Mapping[str, Any], preferred_policy_id: str | None
) -> Mapping[str, Any]:
    if preferred_policy_id:
        found = _find_entry(resilience_catalog, "resilience", "policy_id", preferred_policy_id)
        if found:
            return found
    rows = resilience_catalog.get("resilience")
    if not isinstance(rows, Sequence) or isinstance(rows, str | bytes):
        return {}
    for row in rows:
        if (
            isinstance(row, Mapping)
            and str(row.get("status") or "") == "active"
            and isinstance(row.get("budget_guardrails"), Mapping)
        ):
            return row
    return {}


def _parse_halt_conditions(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return tuple(sorted(VALID_HALT_CONDITIONS))
    cleaned = [
        str(item).strip()
        for item in raw
        if isinstance(item, str) and str(item).strip() in VALID_HALT_CONDITIONS
    ]
    return tuple(dict.fromkeys(cleaned)) or tuple(sorted(VALID_HALT_CONDITIONS))


def _override_mapping(
    budget_config: CycleBudgetConfig | Mapping[str, Any] | None,
    overrides: Mapping[str, Any],
) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    if isinstance(budget_config, CycleBudgetConfig):
        merged.update(
            {
                "policy_id": budget_config.policy_id,
                "max_iterations": budget_config.max_iterations,
                "max_retries": budget_config.max_retries,
                "max_wall_clock_seconds": budget_config.max_wall_clock_seconds,
                "max_latency_ms": budget_config.max_latency_ms,
                "max_total_tokens": budget_config.max_total_tokens,
                "max_cost_usd": budget_config.max_cost_usd,
                "halt_on_consecutive_failures": budget_config.halt_on_consecutive_failures,
                "halt_conditions": list(budget_config.halt_conditions),
            }
        )
    elif isinstance(budget_config, Mapping):
        merged.update(budget_config)
    for key, val in overrides.items():
        if val is not None:
            merged[key] = val
    return merged


def _pick_int(
    ovr: Mapping[str, Any],
    guard: Mapping[str, Any],
    harness_val: Any,
    key: str,
    *,
    minimum: int = 1,
) -> int | None:
    if key in ovr:
        return _opt_int(ovr.get(key), minimum=minimum)
    if (val := _opt_int(guard.get(key), minimum=minimum)) is not None:
        return val
    return _opt_int(harness_val, minimum=minimum)


def _pick_float(
    ovr: Mapping[str, Any],
    guard: Mapping[str, Any],
    harness_val: Any,
    key: str,
    *,
    strict_min: bool = False,
) -> float | None:
    if key in ovr:
        return _opt_float(ovr.get(key), strict_min=strict_min)
    if (val := _opt_float(guard.get(key), strict_min=strict_min)) is not None:
        return val
    return _opt_float(harness_val, strict_min=strict_min)


def resolve_cycle_budget(  # noqa: PLR0913
    *,
    harness_id: str = "dev",
    resilience_policy_id: str | None = None,
    budget_config: CycleBudgetConfig | Mapping[str, Any] | None = None,
    resilience_catalog: Mapping[str, Any] | None = None,
    harnesses_catalog: Mapping[str, Any] | None = None,
    resilience_catalog_path: Path = DEFAULT_RESILIENCE_CATALOG_PATH,
    harnesses_catalog_path: Path = DEFAULT_HARNESSES_CATALOG_PATH,
    apply_default_iteration_cap: bool = True,
    max_iterations: int | None = None,
    max_retries: int | None = None,
    max_wall_clock_seconds: float | None = None,
    max_latency_ms: int | None = None,
    max_total_tokens: int | None = None,
    max_cost_usd: float | None = None,
    halt_on_consecutive_failures: int | None = None,
) -> CycleBudgetConfig:
    """Resolve deterministic budget guardrails from catalogs plus explicit caller overrides."""
    harnesses = _load_catalog(harnesses_catalog, harnesses_catalog_path)
    profile = _find_entry(harnesses, "harnesses", "harness_id", harness_id)
    preferred = (
        resilience_policy_id
        or str(profile.get("budget_resilience_policy_id") or "").strip()
        or DEFAULT_BUDGET_POLICY_ID
    )
    resilience = _load_catalog(resilience_catalog, resilience_catalog_path)
    policy = _find_budget_policy(resilience, preferred)
    raw_guard = policy.get("budget_guardrails")
    guard: Mapping[str, Any] = raw_guard if isinstance(raw_guard, Mapping) else {}
    ovr = _override_mapping(
        budget_config,
        {
            "max_iterations": max_iterations,
            "max_retries": max_retries,
            "max_wall_clock_seconds": max_wall_clock_seconds,
            "max_latency_ms": max_latency_ms,
            "max_total_tokens": max_total_tokens,
            "max_cost_usd": max_cost_usd,
            "halt_on_consecutive_failures": halt_on_consecutive_failures,
        },
    )
    resolved_iters = (
        _pick_int(ovr, guard, profile.get("max_iterations"), "max_iterations")
        if apply_default_iteration_cap or "max_iterations" in ovr
        else None
    )
    resolved_policy_id = str(ovr.get("policy_id") or policy.get("policy_id") or "").strip() or None
    return CycleBudgetConfig(
        policy_id=resolved_policy_id,
        max_iterations=resolved_iters,
        max_retries=_pick_int(ovr, guard, policy.get("max_retries"), "max_retries", minimum=0),
        max_wall_clock_seconds=_pick_float(
            ovr,
            guard,
            profile.get("max_wall_clock_seconds"),
            "max_wall_clock_seconds",
            strict_min=True,
        ),
        max_latency_ms=_pick_int(ovr, guard, None, "max_latency_ms"),
        max_total_tokens=_pick_int(
            ovr, guard, profile.get("max_total_tokens_per_run"), "max_total_tokens"
        ),
        max_cost_usd=_pick_float(ovr, guard, profile.get("max_cost_usd_per_run"), "max_cost_usd"),
        halt_on_consecutive_failures=_pick_int(
            ovr,
            guard,
            profile.get("loop_detection_threshold"),
            "halt_on_consecutive_failures",
        ),
        halt_conditions=_parse_halt_conditions(
            ovr.get("halt_conditions", guard.get("halt_conditions"))
        ),
    )


__all__ = [
    "DEFAULT_BUDGET_POLICY_ID",
    "DEFAULT_HARNESSES_CATALOG_PATH",
    "DEFAULT_RESILIENCE_CATALOG_PATH",
    "VALID_HALT_CONDITIONS",
    "BudgetCheckResult",
    "CycleBudgetConfig",
    "resolve_cycle_budget",
]
