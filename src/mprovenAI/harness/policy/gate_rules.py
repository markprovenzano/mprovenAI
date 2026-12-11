"""Shared catalog gate results and rule evaluators for pre-call and post-call checks."""

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mprovenAI.harness.gates import (
    conversation_history_hits,
    negative_framing_detector,
    stateful_drift_detector,
)
from mprovenAI.harness.policy.support import _extract_penalty
from mprovenAI.harness.validate import load_schema, validate_payload

TEXT_DETECTORS: dict[str, Callable[[str], list[str]]] = {
    "negative_framing_detector": negative_framing_detector,
    "stateful_drift_detector": stateful_drift_detector,
    "conversation_history_hits": conversation_history_hits,
}


@dataclass
class GateEvaluationResult:
    """Structured outcome from dynamic catalog gate and failure-safeguard evaluation."""

    blocked: bool = False
    reason: str | None = None
    gate_id: str | None = None
    failure_ids: list[str] = field(default_factory=list)
    gate_penalties: list[float] = field(default_factory=list)
    failure_penalties: list[float] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    retryable: bool = False
    resilience_policy_id: str | None = None


def _matches_target_scope(gate: Mapping[str, Any], targets: frozenset[str]) -> bool:
    """Return True when any target_scope token matches ``targets``."""
    raw_scope = gate.get("target_scope")
    if not isinstance(raw_scope, list):
        return False
    return any(isinstance(token, str) and token.strip() in targets for token in raw_scope)


def _eval_regex_rule(entry: Mapping[str, Any], text: str) -> list[str]:
    """Evaluate ``detector_ref`` and ``patterns`` against ``text``."""
    hits: list[str] = []
    detector_ref = entry.get("detector_ref")
    if isinstance(detector_ref, str) and detector_ref.strip():
        detector = TEXT_DETECTORS.get(detector_ref.strip())
        if detector is None:
            hits.append(f"unknown detector_ref: {detector_ref}")
        else:
            hits.extend(detector(text))

    patterns = entry.get("patterns")
    if isinstance(patterns, list):
        for raw_pattern in patterns:
            if not isinstance(raw_pattern, str) or not raw_pattern:
                hits.append("invalid non-string regex pattern in catalog")
                continue
            try:
                if re.search(raw_pattern, text):
                    hits.append(f"matched pattern: {raw_pattern}")
            except re.error as exc:
                hits.append(f"invalid regex pattern {raw_pattern!r}: {exc}")
    return hits


def _eval_schema_rule(gate: Mapping[str, Any], payload: Any, base_dir: Path) -> list[str]:
    """Evaluate a catalog ``schema_validation`` rule against an in-memory payload."""
    schema_ref = gate.get("schema_ref")
    if not isinstance(schema_ref, str) or not schema_ref.strip():
        return ["missing schema_ref on schema_validation gate"]
    raw_ref = Path(schema_ref.strip())
    schema_path = raw_ref if raw_ref.is_absolute() else (base_dir / raw_ref)
    if not schema_path.is_file():
        return [f"missing schema file: {schema_path}"]
    try:
        schema = load_schema(schema_path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return [f"invalid schema ({schema_path}): {exc}"]
    return validate_payload(payload, schema)


def _eval_failure_rule(rule: Mapping[str, Any], payload: Mapping[str, Any], text: str) -> bool:
    """Evaluate one active failure rule against a payload mapping and flattened text."""
    check_type = rule.get("check_type")
    if check_type == "required_field":
        field_name = rule.get("field")
        return isinstance(field_name, str) and not bool(payload.get(field_name))
    if check_type == "conditional_required_field":
        cond = rule.get("condition_field")
        req = rule.get("required_field")
        return (
            isinstance(cond, str)
            and isinstance(req, str)
            and bool(payload.get(cond))
            and not bool(payload.get(req))
        )
    if check_type == "forbidden_keys":
        keys = rule.get("forbidden_keys")
        return isinstance(keys, list) and any(
            isinstance(key, str) and key in payload for key in keys
        )
    if check_type == "regex_exclusion":
        return bool(_eval_regex_rule(rule, text))
    return False


def _attach_failure_metadata(
    result: GateEvaluationResult,
    failure_id: str | None,
    failures_by_id: Mapping[str, Mapping[str, Any]],
) -> None:
    """Attach failure_id, rl_penalty, retryable flag, and resilience link to a gate result."""
    if not failure_id:
        return
    if failure_id not in result.failure_ids:
        result.failure_ids.append(failure_id)
    failure = failures_by_id.get(failure_id)
    if failure is None:
        return
    penalty = _extract_penalty(failure, "rl_penalty")
    if penalty is not None:
        result.failure_penalties.append(penalty)
    if failure.get("retryable") is True:
        result.retryable = True
    policy_id = failure.get("resilience_policy_id")
    if isinstance(policy_id, str) and policy_id.strip() and result.resilience_policy_id is None:
        result.resilience_policy_id = policy_id.strip()


def _build_blocked_result(  # noqa: PLR0913
    *,
    reason: str,
    gate_id: str | None,
    failure_id: str | None,
    gates_by_id: Mapping[str, Mapping[str, Any]],
    failures_by_id: Mapping[str, Mapping[str, Any]],
    warnings: Sequence[str] = (),
) -> GateEvaluationResult:
    """Construct a blocked GateEvaluationResult populated with catalog RL weights."""
    result = GateEvaluationResult(
        blocked=True,
        reason=reason,
        gate_id=gate_id,
        warnings=list(warnings),
    )
    gate = gates_by_id.get(gate_id) if gate_id else None
    gate_penalty = _extract_penalty(gate, "rl_penalty_weight")
    if gate_penalty is not None:
        result.gate_penalties.append(gate_penalty)
    resolved_failure = failure_id
    if resolved_failure is None and isinstance(gate, Mapping):
        raw_fid = gate.get("failure_id")
        if isinstance(raw_fid, str) and raw_fid.strip():
            resolved_failure = raw_fid.strip()
    _attach_failure_metadata(result, resolved_failure, failures_by_id)
    return result
