"""Offline behavioral runtime invariant suite for ``adapter_runtime_invariants_gate``."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from adapters.runtime_invariants.budget_and_cutoff_checks import (
    check_budget_caps_neuron_settling_and_cooperative_cutoff,
)
from adapters.runtime_invariants.discovery_checks import (
    check_zero_cost_discovery_hygiene_and_catalog_immutability,
)
from adapters.runtime_invariants.drain_and_discovery_checks import (
    check_distinct_family_diversity_and_local_fallback,
)
from adapters.runtime_invariants.fixtures import isolated_runtime_env
from adapters.runtime_invariants.secret_and_checker_checks import (
    check_checker_fault_isolation_and_anti_spin_loop,
    check_secret_override_propagation_and_error_taxonomy,
)

InvariantCheckFn = Callable[[], list[str]]


@dataclass(frozen=True)
class InvariantResult:
    """Outcome of running one behavioral runtime invariant check."""

    name: str
    passed: bool
    errors: tuple[str, ...]
    duration_ms: int


ALL_INVARIANT_CHECKS: tuple[tuple[str, InvariantCheckFn], ...] = (
    (
        "secret_override_propagation_and_error_taxonomy",
        check_secret_override_propagation_and_error_taxonomy,
    ),
    (
        "checker_fault_isolation_and_anti_spin_loop",
        check_checker_fault_isolation_and_anti_spin_loop,
    ),
    (
        "distinct_family_diversity_and_local_fallback",
        check_distinct_family_diversity_and_local_fallback,
    ),
    (
        "budget_caps_neuron_settling_and_cooperative_cutoff",
        check_budget_caps_neuron_settling_and_cooperative_cutoff,
    ),
    (
        "zero_cost_discovery_hygiene_and_catalog_immutability",
        check_zero_cost_discovery_hygiene_and_catalog_immutability,
    ),
)


def run_adapter_runtime_invariants(
    checks: Sequence[tuple[str, InvariantCheckFn]] | None = None,
) -> list[InvariantResult]:
    """Execute all offline adapter runtime invariant checks inside an isolated environment."""
    selected = tuple(ALL_INVARIANT_CHECKS if checks is None else checks)
    results: list[InvariantResult] = []
    with isolated_runtime_env():
        for name, check_fn in selected:
            started = time.monotonic()
            try:
                errs = tuple(str(e) for e in check_fn() if str(e).strip())
            except Exception as exc:  # noqa: BLE001
                errs = (f"unexpected exception: {type(exc).__name__}: {exc}",)
            elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
            results.append(
                InvariantResult(name=name, passed=not errs, errors=errs, duration_ms=elapsed_ms)
            )
    return results


__all__ = [
    "ALL_INVARIANT_CHECKS",
    "InvariantCheckFn",
    "InvariantResult",
    "run_adapter_runtime_invariants",
]
