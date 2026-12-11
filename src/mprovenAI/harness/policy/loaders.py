"""Defensive catalog loaders for gates, failures, resilience, formats, topologies, and telemetry."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mprovenAI.harness.policy.constants import (
    FAILURES_CATALOG_PATH,
    GATES_CATALOG_PATH,
    INPUT_FORMATS_CATALOG_PATH,
    LOOP_TOPOLOGIES_CATALOG_PATH,
    RESILIENCE_CATALOG_PATH,
    TELEMETRY_CATALOG_PATH,
)
from mprovenAI.harness.policy.support import _load_json_dict, _non_blank_str


def _applies_to_harness(gate: Mapping[str, Any], harness_id: str) -> bool:
    """Return True when ``gate`` applies to ``harness_id`` according to applies_to_harnesses."""
    scopes = gate.get("applies_to_harnesses")
    if scopes is None:
        return True
    if not isinstance(scopes, list) or not scopes:
        return False
    normalized = {str(item).strip() for item in scopes if isinstance(item, str) and item.strip()}
    return "all" in normalized or harness_id in normalized


def load_runtime_gates(
    path: Path = GATES_CATALOG_PATH,
    *,
    execution_phase: str,
    harness_id: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Defensively load active runtime gates for one execution phase and harness profile."""
    data, load_error = _load_json_dict(path)
    if load_error is not None or data is None:
        return [], [load_error or f"unable to load {path}"]

    raw_gates = data.get("gates")
    if not isinstance(raw_gates, list):
        return [], [f"{path}: missing or invalid 'gates' array"]

    matched: list[dict[str, Any]] = []
    errors: list[str] = []
    for index, entry in enumerate(raw_gates):
        if not isinstance(entry, dict):
            errors.append(f"{path}: gates[{index}] expected JSON object")
            continue
        check_id = entry.get("check_id")
        gate_type = entry.get("gate_type")
        if not isinstance(check_id, str) or not check_id.strip():
            errors.append(f"{path}: gates[{index}] missing valid check_id")
            continue
        if not isinstance(gate_type, str) or not gate_type.strip():
            errors.append(f"{path}: gates[{index}] ({check_id}) missing valid gate_type")
            continue
        if (
            entry.get("status") == "active"
            and entry.get("execution_phase") == execution_phase
            and _applies_to_harness(entry, harness_id)
        ):
            matched.append(entry)
    return matched, errors


def load_runtime_failures(
    path: Path = FAILURES_CATALOG_PATH,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Defensively load failure rules from ``catalogs/failures.json``."""
    data, load_error = _load_json_dict(path)
    if load_error is not None or data is None:
        return [], [load_error or f"unable to load {path}"]

    raw_failures = data.get("failures")
    if not isinstance(raw_failures, list):
        return [], [f"{path}: missing or invalid 'failures' array"]

    failures: list[dict[str, Any]] = []
    errors: list[str] = []
    for index, entry in enumerate(raw_failures):
        if not isinstance(entry, dict):
            errors.append(f"{path}: failures[{index}] expected JSON object")
            continue
        failure_id = entry.get("failure_id")
        if not isinstance(failure_id, str) or not failure_id.strip():
            errors.append(f"{path}: failures[{index}] missing valid failure_id")
            continue
        failures.append(entry)
    return failures, errors


def load_resilience_catalog(
    path: Path = RESILIENCE_CATALOG_PATH,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Defensively load resilience policies keyed by ``policy_id``."""
    data, load_error = _load_json_dict(path)
    if load_error is not None or data is None:
        return {}, [load_error or f"unable to load {path}"]

    raw_policies = data.get("resilience")
    if not isinstance(raw_policies, list):
        return {}, [f"{path}: missing or invalid 'resilience' array"]

    policies: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for index, entry in enumerate(raw_policies):
        if not isinstance(entry, dict):
            errors.append(f"{path}: resilience[{index}] expected JSON object")
            continue
        policy_id = entry.get("policy_id")
        if not isinstance(policy_id, str) or not policy_id.strip():
            errors.append(f"{path}: resilience[{index}] missing valid policy_id")
            continue
        policies[policy_id.strip()] = entry
    return policies, errors


def load_input_formats_catalog(
    path: Path = INPUT_FORMATS_CATALOG_PATH,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Defensively load projection profiles keyed by ``format_id``."""
    data, load_error = _load_json_dict(path)
    if load_error is not None or data is None:
        return {}, [load_error or f"unable to load {path}"]

    raw_formats = data.get("input_formats")
    if not isinstance(raw_formats, list):
        return {}, [f"{path}: missing or invalid 'input_formats' array"]

    formats: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for index, entry in enumerate(raw_formats):
        if not isinstance(entry, dict):
            errors.append(f"{path}: input_formats[{index}] expected JSON object")
            continue
        format_id = entry.get("format_id")
        if not isinstance(format_id, str) or not format_id.strip():
            errors.append(f"{path}: input_formats[{index}] missing valid format_id")
            continue
        formats[format_id.strip()] = entry
    return formats, errors


def resolve_input_format(  # noqa: PLR0913
    formats: Mapping[str, Mapping[str, Any]],
    *,
    explicit_format_id: str | None = None,
    profile: Mapping[str, Any] | None = None,
    goal: Mapping[str, Any] | None = None,
    retry_policy: Mapping[str, Any] | None = None,
    is_retry: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    """Select an input-format projection profile declaratively from catalog entries."""
    if is_retry and isinstance(retry_policy, Mapping):
        retry_fmt = _non_blank_str(retry_policy.get("retry_input_format_id"))
        if retry_fmt is not None and retry_fmt in formats:
            return dict(formats[retry_fmt]), None

    requested = _non_blank_str(explicit_format_id)
    if requested is None and isinstance(goal, Mapping):
        requested = _non_blank_str(goal.get("input_format_id"))
    if requested is not None:
        if requested in formats:
            return dict(formats[requested]), None
        return None, f"input_format missing from catalog: {requested}"

    if isinstance(profile, Mapping):
        default_id = _non_blank_str(profile.get("default_input_format_id"))
        if default_id is not None and default_id in formats:
            return dict(formats[default_id]), None

    for entry in formats.values():
        if entry.get("status") == "active":
            return dict(entry), None
    return None, None


def load_loop_topologies_catalog(
    path: Path = LOOP_TOPOLOGIES_CATALOG_PATH,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Defensively load selectable loop topologies keyed by ``topology_id``."""
    data, load_error = _load_json_dict(path)
    if load_error is not None or data is None:
        return {}, [load_error or f"unable to load {path}"]

    raw_topologies = data.get("loop_topologies")
    if not isinstance(raw_topologies, list):
        return {}, [f"{path}: missing or invalid 'loop_topologies' array"]

    topologies: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for index, entry in enumerate(raw_topologies):
        if not isinstance(entry, dict):
            errors.append(f"{path}: loop_topologies[{index}] expected JSON object")
            continue
        topology_id = entry.get("topology_id")
        if not isinstance(topology_id, str) or not topology_id.strip():
            errors.append(f"{path}: loop_topologies[{index}] missing valid topology_id")
            continue
        stages = entry.get("execution_stages")
        if not isinstance(stages, list) or not stages:
            errors.append(
                f"{path}: loop_topologies[{index}] ({topology_id}) missing execution_stages"
            )
            continue
        topologies[topology_id.strip()] = entry
    return topologies, errors


def resolve_loop_topology(
    topologies: Mapping[str, Mapping[str, Any]],
    *,
    explicit_topology_id: str | None = None,
    profile: Mapping[str, Any] | None = None,
    goal: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve a selectable loop topology from override, goal_context, or harness profile."""
    requested = _non_blank_str(explicit_topology_id)
    if requested is None and isinstance(goal, Mapping):
        requested = _non_blank_str(goal.get("loop_topology_id"))
    if requested is not None:
        return (
            (dict(topologies[requested]), None)
            if requested in topologies
            else (None, f"loop_topology missing from catalog: {requested}")
        )

    if isinstance(profile, Mapping):
        if "execution_stages" in profile:
            return (
                None,
                "harness profile defines retired inline execution_stages; "
                "specify default_loop_topology_id referencing catalogs/loop_topologies.json",
            )
        default_id = _non_blank_str(profile.get("default_loop_topology_id"))
        if default_id is not None:
            return (
                (dict(topologies[default_id]), None)
                if default_id in topologies
                else (None, f"profile default_loop_topology_id missing from catalog: {default_id}")
            )

    first_active = next(
        (dict(entry) for entry in topologies.values() if entry.get("status") == "active"),
        None,
    )
    return first_active, None


def load_telemetry_catalog(
    path: Path = TELEMETRY_CATALOG_PATH,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Defensively load telemetry pipeline entries keyed by ``telemetry_id``."""
    data, load_error = _load_json_dict(path)
    if load_error is not None or data is None:
        return {}, [load_error or f"unable to load {path}"]
    raw_entries = data.get("telemetry")
    if not isinstance(raw_entries, list):
        return {}, [f"{path}: missing or invalid 'telemetry' array"]
    pipelines: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for index, entry in enumerate(raw_entries):
        if not isinstance(entry, dict):
            errors.append(f"{path}: telemetry[{index}] expected JSON object")
            continue
        telemetry_id = entry.get("telemetry_id")
        if not isinstance(telemetry_id, str) or not telemetry_id.strip():
            errors.append(f"{path}: telemetry[{index}] missing valid telemetry_id")
            continue
        pipelines[telemetry_id.strip()] = entry
    return pipelines, errors
