"""Gate runners for pure-stdlib AST architecture ratchet gates."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mprovenAI.harness.architecture_checks import (
    adapter_layer_dag_check,
    function_length_ratchet_check,
)


def _run_function_length_ratchet_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Enforce ``max_function_lines <= 60`` with a non-increasing per-function ratchet."""
    raw_policy = gate.get("function_length_ratchet_policy")
    findings = function_length_ratchet_check(
        base_dir, policy=raw_policy if isinstance(raw_policy, Mapping) else None
    )
    if findings:
        print(f"HIT function_length_ratchet_gate: {findings}")
        return True
    print("PASS function_length_ratchet_gate")
    return False


def _run_adapter_layer_dag_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Enforce one-way adapter layer ordering, cycle ratchet, and PLC0415 lazy-import cap."""
    raw_policy = gate.get("adapter_layer_dag_policy")
    findings = adapter_layer_dag_check(
        base_dir, policy=raw_policy if isinstance(raw_policy, Mapping) else None
    )
    if findings:
        print(f"HIT adapter_layer_dag_gate: {findings}")
        return True
    print("PASS adapter_layer_dag_gate")
    return False


__all__ = [
    "_run_adapter_layer_dag_gate",
    "_run_function_length_ratchet_gate",
]
