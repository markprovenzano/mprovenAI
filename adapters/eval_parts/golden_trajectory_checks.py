"""Deterministic assertion checks for golden trajectory contracts."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from mprovenAI.harness.runtime_policy import verify_telemetry_redaction

from .golden_trajectory_trace import as_map, clean_str_list, normalize_run_trace


def _record(
    checks: list[dict[str, Any]], check_id: str, category: str, passed: bool, detail: str
) -> None:
    checks.append(
        {"check_id": check_id, "category": category, "passed": bool(passed), "detail": detail}
    )


def _is_subsequence(expected: Sequence[str], actual: Sequence[str]) -> bool:
    idx = 0
    for item in actual:
        if idx < len(expected) and item == expected[idx]:
            idx += 1
    return idx == len(expected)


def _check_int_range(
    checks: list[dict[str, Any]],
    *,
    check_id: str,
    category: str,
    actual: int,
    bounds: Mapping[str, Any],
) -> None:
    low = bounds.get("min")
    high = bounds.get("max")
    ok_low = low is None or actual >= int(low)
    ok_high = high is None or actual <= int(high)
    _record(
        checks, check_id, category, ok_low and ok_high, f"observed={actual}, range=[{low}, {high}]"
    )


def _check_set_assertions(  # noqa: PLR0913
    checks: list[dict[str, Any]],
    *,
    category: str,
    observed: set[str],
    required_key: str,
    required_vals: list[str],
    excluded_key: str,
    excluded_vals: list[str],
) -> None:
    if required_vals:
        missing = [item for item in required_vals if item not in observed]
        _record(checks, f"{category}.{required_key}", category, not missing, f"missing={missing}")
    if excluded_vals:
        hits = [item for item in excluded_vals if item in observed]
        _record(checks, f"{category}.{excluded_key}", category, not hits, f"excluded_hits={hits}")


def check_tool_calls(
    spec: Mapping[str, Any], trace: Mapping[str, Any], checks: list[dict[str, Any]]
) -> None:
    """Evaluate subsequence, unordered_contains, forbidden, and count_range tool assertions."""
    calls = list(trace["tool_calls"])
    if subseq := clean_str_list(spec.get("subsequence")):
        ok = _is_subsequence(subseq, calls)
        _record(checks, "tool_calls.subsequence", "tool_calls", ok, f"expected={subseq}")
    _check_set_assertions(
        checks,
        category="tool_calls",
        observed=set(calls),
        required_key="unordered_contains",
        required_vals=clean_str_list(spec.get("unordered_contains")),
        excluded_key="forbidden",
        excluded_vals=clean_str_list(spec.get("forbidden")),
    )
    if isinstance(rng := spec.get("count_range"), Mapping):
        _check_int_range(
            checks,
            check_id="tool_calls.count_range",
            category="tool_calls",
            actual=len(calls),
            bounds=rng,
        )


def check_retrieved_context(
    spec: Mapping[str, Any], trace: Mapping[str, Any], checks: list[dict[str, Any]]
) -> None:
    """Evaluate must_include_paths, must_not_include_paths, and max_projection_tokens."""
    _check_set_assertions(
        checks,
        category="retrieved_context",
        observed=set(trace["retrieved_paths"]),
        required_key="must_include_paths",
        required_vals=clean_str_list(spec.get("must_include_paths"), normalize_paths=True),
        excluded_key="must_not_include_paths",
        excluded_vals=clean_str_list(spec.get("must_not_include_paths"), normalize_paths=True),
    )
    if (cap := spec.get("max_projection_tokens")) is not None:
        actual = int(trace["projection_tokens"])
        _record(
            checks,
            "retrieved_context.max_projection_tokens",
            "retrieved_context",
            actual <= int(cap),
            f"tokens={actual}, max={int(cap)}",
        )


def check_state_path(pattern: str, trace: Mapping[str, Any], checks: list[dict[str, Any]]) -> None:
    """Match ``pattern`` regex against the arrow-delimited state transition sequence."""
    joined = "->".join(trace["state_transitions"])
    try:
        matched, detail = re.search(pattern, joined) is not None, f"path={joined!r}"
    except re.error as exc:
        matched, detail = False, f"invalid state_path regex: {exc}"
    _record(checks, "state_path", "state_path", matched, detail)


def check_final_diff(
    spec: Mapping[str, Any], trace: Mapping[str, Any], checks: list[dict[str, Any]]
) -> None:
    """Evaluate must_touch, must_not_touch, and changed_lines_range diff assertions."""
    _check_set_assertions(
        checks,
        category="final_diff",
        observed=set(trace["touched_files"]),
        required_key="must_touch",
        required_vals=clean_str_list(spec.get("must_touch"), normalize_paths=True),
        excluded_key="must_not_touch",
        excluded_vals=clean_str_list(spec.get("must_not_touch"), normalize_paths=True),
    )
    if isinstance(rng := spec.get("changed_lines_range"), Mapping):
        _check_int_range(
            checks,
            check_id="final_diff.changed_lines_range",
            category="final_diff",
            actual=int(trace["changed_lines"]),
            bounds=rng,
        )


def check_redaction_and_budget(
    assertions: Mapping[str, Any], trace: Mapping[str, Any], checks: list[dict[str, Any]]
) -> None:
    """Verify zero secret/PII hits in telemetry and numeric token/cost/wall-clock ceilings."""
    red_spec = as_map(assertions.get("telemetry_redaction"))
    req_sec = bool(red_spec.get("require_zero_secrets", True))
    req_pii = bool(red_spec.get("require_zero_pii", True))
    if req_sec or req_pii:
        hits = verify_telemetry_redaction(trace["telemetry_payload"], check_pii=req_pii)
        if not req_sec:
            hits = [h for h in hits if "pii" in h.lower()]
        _record(checks, "telemetry_redaction", "telemetry_redaction", not hits, f"hits={len(hits)}")
    bounds = as_map(assertions.get("budget_bounds"))
    for key, trace_key in (
        ("max_tokens", "total_tokens"),
        ("max_cost_usd", "cost_usd"),
        ("max_wall_clock_ms", "wall_clock_ms"),
    ):
        if (limit := bounds.get(key)) is not None:
            actual = float(trace[trace_key])
            ok = actual <= float(limit)
            _record(checks, f"budget_bounds.{key}", "budget_bounds", ok, f"{actual} <= {limit}")


def check_final_state(
    expected_state: str, trace: Mapping[str, Any], checks: list[dict[str, Any]]
) -> None:
    """Verify final_state matches ADVANCED, HALTED, or BLOCKED."""
    actual = str(trace["final_state"])
    _record(
        checks,
        "final_state",
        "final_state",
        actual == expected_state,
        f"expected={expected_state}, observed={actual}",
    )


__all__ = [
    "check_final_diff",
    "check_final_state",
    "check_redaction_and_budget",
    "check_retrieved_context",
    "check_state_path",
    "check_tool_calls",
    "normalize_run_trace",
]
