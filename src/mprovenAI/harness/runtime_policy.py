"""Runtime catalog gate evaluation, approval policy, resilience, and roadblock capture.

Provides pure, defensively loaded runtime helpers consumed by ``mprovenAI.harness.harness``
for dynamic ``pre_call`` and ``post_call`` gate enforcement, Failure catalog safeguards,
declarative ``approval_policy`` evaluation, bounded resilience retries, roadblock
capture/deduplication, and schema-valid RL trajectory construction.
"""

import json
import re
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

from mprovenAI.harness.code_checks import (
    PII_PATTERNS,
    SECRET_PATTERNS,
    scan_text_for_pii,
    scan_text_for_secrets,
)
from mprovenAI.harness.gates import (
    conversation_history_hits,
    negative_framing_detector,
    projected_payload_history_hits,
    stateful_drift_detector,
)
from mprovenAI.harness.validate import (
    evaluate_step_decision,
    load_schema,
    validate_ledger_state,
    validate_payload,
)

GATES_CATALOG_PATH = Path("catalogs/gates.json")
FAILURES_CATALOG_PATH = Path("catalogs/failures.json")
RESILIENCE_CATALOG_PATH = Path("catalogs/resilience.json")
INPUT_FORMATS_CATALOG_PATH = Path("catalogs/input_formats.json")
LOOP_TOPOLOGIES_CATALOG_PATH = Path("catalogs/loop_topologies.json")
TELEMETRY_CATALOG_PATH = Path("catalogs/telemetry.json")
ROADMAP_CATALOG_PATH = Path("catalogs/roadmap.json")
ROADMAP_COMPLETED_CATALOG_PATH = Path("catalogs/roadmap_completed.json")
ROADBLOCK_SCHEMA_PATH = Path("catalogs/schemas/roadblock_record.json")
RL_TRAJECTORY_SCHEMA_PATH = Path("catalogs/schemas/rl_trajectory_record.json")

PRIORITY_SIGNAL_KEYS: tuple[str, ...] = (
    "compounding_leverage",
    "unblocks_count",
    "risk_reduction",
    "readiness",
    "effort_inverse",
)
VALID_PRIORITY_TIE_BREAKERS: frozenset[str] = frozenset({"slice_id_asc", "catalog_order"})
WEIGHT_SUM_TOLERANCE = 1e-6
MAX_DEPENDENCY_BLOCKED_PENALTY = 2.0
DEFAULT_ROADMAP_PRIORITIZATION_POLICY: dict[str, Any] = {
    "policy_version": "0.1.0",
    "eligible_statuses": ["planned", "in_progress"],
    "deferred_statuses": ["deferred"],
    "enforce_dependency_readiness": True,
    "dependency_blocked_penalty": 0.5,
    "weights": {
        "compounding_leverage": 0.35,
        "unblocks_count": 0.2,
        "risk_reduction": 0.2,
        "readiness": 0.15,
        "effort_inverse": 0.1,
    },
    "tie_breaker": "slice_id_asc",
}

MAX_LEDGER_ROADBLOCKS = 25
MAX_ROADBLOCK_SUMMARY_CHARS = 240

VALID_ROADBLOCK_PERSISTENCE_MODES: frozenset[str] = frozenset(
    {
        "ledger_embedded",
        "companion_jsonl",
        "dual_ledger_and_jsonl",
        "callback_only",
    }
)
VALID_PACING_MODES: frozenset[str] = frozenset({"schedule_only", "sleep_enabled"})
VALID_USAGE_UPDATE_MODES: frozenset[str] = frozenset(
    {"none", "in_memory_retry", "propagate_to_caller"}
)
DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS = 60
DEFAULT_OFFLINE_COOLDOWN_SECONDS = 30
DEFAULT_USAGE_UPDATE_POLICY: dict[str, Any] = {
    "mode": "none",
    "rate_limit_cooldown_seconds": 0,
    "offline_cooldown_seconds": 0,
    "mark_degraded_on_timeout": False,
}

VALID_GOAL_COMPLEXITIES: frozenset[str] = frozenset({"minimal", "standard", "high_stakes"})
VALID_APPROVAL_MODES: frozenset[str] = frozenset(
    {"none", "on_mutation", "on_high_stakes", "always"}
)
VALID_ROADBLOCK_SOURCES: frozenset[str] = frozenset(
    {
        "pre_call_gate",
        "post_call_gate",
        "adversarial_review",
        "handler_error",
        "resilience_escalation",
        "human_rejection",
        "crawling_review",
    }
)
PRE_CALL_FAILURE_CHECK_TYPES: frozenset[str] = frozenset({"forbidden_keys", "regex_exclusion"})
PRE_CALL_TARGET_SCOPES: frozenset[str] = frozenset({"projected_context", "all", "*"})
POST_CALL_STEP_SCOPES: frozenset[str] = frozenset({"step_decision", "all", "*"})
POST_CALL_LEDGER_SCOPES: frozenset[str] = frozenset({"ledger/current.json", "ledger"})

TEXT_DETECTORS: dict[str, Callable[[str], list[str]]] = {
    "negative_framing_detector": negative_framing_detector,
    "stateful_drift_detector": stateful_drift_detector,
    "conversation_history_hits": conversation_history_hits,
}

DEFAULT_RESILIENCE_POLICY: dict[str, Any] = {
    "policy_id": "deterministic_gate_block",
    "retry_triggers": [],
    "escalation_sequence": ["block_step", "preserve_ledger", "surface_disagreement"],
    "max_retries": 0,
    "backoff_strategy": "none",
    "base_delay_ms": 0,
    "pacing_mode": "schedule_only",
    "usage_update_policy": dict(DEFAULT_USAGE_UPDATE_POLICY),
    "circuit_breaker_threshold": 1,
    "idempotency_required": True,
    "rl_reward_penalty": -1.0,
    "inject_error_trace": True,
    "expand_context_on_retry": False,
    "temperature_bump": 0.0,
    "retry_input_format_id": None,
    "emit_roadblock_on_trip": True,
    "status": "active",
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


def _utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp string with trailing Z."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_json_dict(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Defensively read a UTF-8 JSON object from disk without raising exceptions."""
    if not path.is_file():
        return None, f"catalog file missing: {path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"malformed or unreadable JSON ({path}): {exc}"
    if not isinstance(data, dict):
        return None, f"expected JSON object at root ({path})"
    return data, None


def _applies_to_harness(gate: Mapping[str, Any], harness_id: str) -> bool:
    """Return True when ``gate`` applies to ``harness_id`` according to applies_to_harnesses."""
    scopes = gate.get("applies_to_harnesses")
    if scopes is None:
        return True
    if not isinstance(scopes, list) or not scopes:
        return False
    normalized = {str(item).strip() for item in scopes if isinstance(item, str) and item.strip()}
    return "all" in normalized or harness_id in normalized


def _matches_target_scope(gate: Mapping[str, Any], targets: frozenset[str]) -> bool:
    """Return True when any target_scope token matches ``targets``."""
    raw_scope = gate.get("target_scope")
    if not isinstance(raw_scope, list):
        return False
    return any(isinstance(token, str) and token.strip() in targets for token in raw_scope)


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


def _flatten_payload_text(payload: Any) -> str:
    """Flatten string fields and nested string collections into searchable text."""
    if isinstance(payload, str):
        return payload
    if isinstance(payload, Mapping):
        chunks = [_flatten_payload_text(value) for value in payload.values()]
        return " ".join(chunk for chunk in chunks if chunk)
    if isinstance(payload, Sequence) and not isinstance(payload, bytes | bytearray):
        chunks = [_flatten_payload_text(item) for item in payload]
        return " ".join(chunk for chunk in chunks if chunk)
    return ""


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


def _extract_penalty(entry: Mapping[str, Any] | None, key: str) -> float | None:
    """Extract a non-positive numeric RL penalty from a catalog entry when present."""
    if not isinstance(entry, Mapping):
        return None
    raw = entry.get(key)
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        return min(0.0, float(raw))
    return None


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


def _core_pre_call_violation(
    projected: Mapping[str, Any],
    context: str,
) -> tuple[str, str, str] | None:
    """Run locked core pre-call invariants returning (reason, gate_id, failure_id) on hit."""
    payload_history = projected_payload_history_hits(projected)
    if payload_history:
        return (
            f"conversation history keys in projected payload: {payload_history}",
            "projected_prompt_history_check",
            "raw_conversation_history",
        )
    history_hits = conversation_history_hits(context)
    if history_hits:
        return (
            f"conversation history in context: {history_hits}",
            "conversation_history_check",
            "raw_conversation_history",
        )
    framing_hits = negative_framing_detector(context)
    if framing_hits:
        return (
            f"negative framing in context: {framing_hits}",
            "negative_framing_detector",
            "negative_framing",
        )
    drift_hits = stateful_drift_detector(context)
    if drift_hits:
        return (
            f"stateful drift in context: {drift_hits}",
            "stateful_drift_detector",
            "drift",
        )
    secret_hits = scan_text_for_secrets(context)
    if secret_hits:
        return (
            f"unredacted secret in context: {secret_hits}",
            "runtime_secret_redaction_gate",
            "secret_leak_detected",
        )
    return None


def _eval_pre_call_gate_entry(
    gate: Mapping[str, Any],
    projected: Mapping[str, Any],
    combined_text: str,
    base_dir: Path,
) -> tuple[list[str], str | None]:
    """Evaluate one active pre_call catalog gate entry."""
    gate_type = str(gate.get("gate_type", ""))
    check_id = str(gate.get("check_id", "unknown"))
    if gate_type == "regex_exclusion":
        return (_eval_regex_rule(gate, combined_text), None)
    if gate_type == "schema_validation":
        return (_eval_schema_rule(gate, projected, base_dir), None)
    if gate_type == "python_check" and check_id == "projected_prompt_history_check":
        hits = projected_payload_history_hits(projected) + conversation_history_hits(combined_text)
        return (hits, None)
    if gate_type == "python_check" and check_id == "runtime_secret_redaction_gate":
        secret_hits = scan_text_for_secrets(combined_text)
        if secret_hits:
            return ([f"secret:{label}" for label in secret_hits], "secret_leak_detected")
        pii_hits = scan_text_for_pii(combined_text)
        if pii_hits:
            return ([f"pii:{label}" for label in pii_hits], "pii_leak_detected")
    return ([], None)


def _run_pre_call_dynamic_gates(  # noqa: PLR0913
    gates: Sequence[Mapping[str, Any]],
    projected: Mapping[str, Any],
    combined_text: str,
    *,
    gates_by_id: Mapping[str, Mapping[str, Any]],
    failures_by_id: Mapping[str, Mapping[str, Any]],
    base_dir: Path,
) -> tuple[GateEvaluationResult | None, list[str]]:
    """Evaluate active pre_call catalog gates against projected context."""
    warnings: list[str] = []
    for gate in gates:
        if not _matches_target_scope(gate, PRE_CALL_TARGET_SCOPES):
            continue
        hits, detected_failure = _eval_pre_call_gate_entry(gate, projected, combined_text, base_dir)
        if not hits:
            continue
        check_id = str(gate["check_id"])
        message = f"pre-call gate {check_id} blocked: {hits}"
        if gate.get("blocking", True) is False:
            warnings.append(message)
            continue
        blocked = _build_blocked_result(
            reason=message,
            gate_id=check_id,
            failure_id=detected_failure,
            gates_by_id=gates_by_id,
            failures_by_id=failures_by_id,
            warnings=warnings,
        )
        return blocked, warnings
    return None, warnings


def _check_pre_call_failures(  # noqa: PLR0913
    failures: Sequence[Mapping[str, Any]],
    projected: Mapping[str, Any],
    combined_text: str,
    *,
    gates_by_id: Mapping[str, Mapping[str, Any]],
    failures_by_id: Mapping[str, Mapping[str, Any]],
    warnings: Sequence[str],
) -> GateEvaluationResult | None:
    """Evaluate active pre-call Failure catalog safeguards against projected context."""
    for rule in failures:
        if (
            rule.get("status") == "active"
            and rule.get("check_type") in PRE_CALL_FAILURE_CHECK_TYPES
            and _eval_failure_rule(rule, projected, combined_text)
        ):
            fid = str(rule["failure_id"])
            return _build_blocked_result(
                reason=f"pre-call failure safeguard triggered: {fid}",
                gate_id="failure_mode_safeguard_check",
                failure_id=fid,
                gates_by_id=gates_by_id,
                failures_by_id=failures_by_id,
                warnings=warnings,
            )
    return None


def evaluate_pre_call_catalog_gates(  # noqa: PLR0913
    projected: Mapping[str, Any],
    context: str,
    *,
    harness_id: str,
    gates_path: Path = GATES_CATALOG_PATH,
    failures_path: Path = FAILURES_CATALOG_PATH,
    base_dir: Path = Path("."),
) -> GateEvaluationResult:
    """Evaluate core invariants plus active pre_call catalog gates and failure safeguards."""
    gates, gate_errors = load_runtime_gates(
        gates_path,
        execution_phase="pre_call",
        harness_id=harness_id,
    )
    failures, failure_errors = load_runtime_failures(failures_path)
    if gate_errors or failure_errors:
        all_errors = "; ".join(gate_errors + failure_errors)
        return GateEvaluationResult(
            blocked=True,
            reason=f"pre-call catalog load failed: {all_errors}",
            gate_id="catalog_integrity_check",
            failure_ids=["schema_extra_field"],
        )

    gates_by_id = {str(g["check_id"]): g for g in gates}
    failures_by_id = {str(f["failure_id"]): f for f in failures}

    core_hit = _core_pre_call_violation(projected, context)
    if core_hit is not None:
        reason, gate_id, failure_id = core_hit
        return _build_blocked_result(
            reason=reason,
            gate_id=gate_id,
            failure_id=failure_id,
            gates_by_id=gates_by_id,
            failures_by_id=failures_by_id,
        )

    combined_text = f"{context} {_flatten_payload_text(projected)}".strip()
    gate_block, warnings = _run_pre_call_dynamic_gates(
        gates,
        projected,
        combined_text,
        gates_by_id=gates_by_id,
        failures_by_id=failures_by_id,
        base_dir=base_dir,
    )
    if gate_block is not None:
        return gate_block

    failure_block = _check_pre_call_failures(
        failures,
        projected,
        combined_text,
        gates_by_id=gates_by_id,
        failures_by_id=failures_by_id,
        warnings=warnings,
    )
    if failure_block is not None:
        return failure_block
    return GateEvaluationResult(blocked=False, warnings=warnings)


def _classify_core_post_call_reason(reason: str) -> tuple[str, str]:
    """Map core step-decision failure text to catalog gate_id and failure_id."""
    if reason.startswith("negative framing"):
        return ("negative_framing_detector", "negative_framing")
    if reason.startswith("stateful drift"):
        return ("stateful_drift_detector", "drift")
    if reason.startswith("conversation history"):
        return ("conversation_history_check", "raw_conversation_history")
    if "handoff_summary" in reason:
        return ("handoff_presence_gate", "missing_handoff")
    return ("structural_validator", "schema_extra_field")


def _check_text_secret_or_pii(text: str) -> tuple[list[str], str | None]:
    """Return sensitive-data hit labels and corresponding failure_id for ``text``."""
    secret_hits = scan_text_for_secrets(text)
    if secret_hits:
        return ([f"secret:{label}" for label in secret_hits], "secret_leak_detected")
    pii_hits = scan_text_for_pii(text)
    if pii_hits:
        return ([f"pii:{label}" for label in pii_hits], "pii_leak_detected")
    return ([], None)


def _first_active_failure_hit(
    failures: Sequence[Mapping[str, Any]],
    delta: Mapping[str, Any],
    delta_text: str,
) -> tuple[list[str], str | None]:
    """Return the first active Failure catalog safeguard hit against ``delta``."""
    for rule in failures:
        if (
            rule.get("status") == "active"
            and isinstance(rule.get("check_type"), str)
            and _eval_failure_rule(rule, delta, delta_text)
        ):
            fid = str(rule["failure_id"])
            return ([f"failure rule triggered: {fid}"], fid)
    return ([], None)


def _eval_post_call_python_check(
    check_id: str,
    delta: Mapping[str, Any],
    delta_text: str,
    failures: Sequence[Mapping[str, Any]],
) -> tuple[list[str], str | None]:
    """Evaluate a registered post_call python_check against ``delta``."""
    outcome: tuple[list[str], str | None] = ([], None)
    if check_id == "handoff_presence_gate":
        summary = delta.get("handoff_summary", "")
        if not (isinstance(summary, str) and summary.strip()):
            outcome = (["missing non-empty handoff_summary"], "missing_handoff")
    elif check_id == "source_of_truth_drift_check":
        changed = bool(delta.get("new_domain_term") or delta.get("architecture_change"))
        if changed and not bool(delta.get("source_of_truth_updated")):
            outcome = (
                ["source_of_truth_updated required for domain change"],
                "source_of_truth_mismatch",
            )
    elif check_id == "failure_mode_safeguard_check":
        outcome = _first_active_failure_hit(failures, delta, delta_text)
    elif check_id == "runtime_secret_redaction_gate":
        outcome = _check_text_secret_or_pii(delta_text)
    return outcome


def _eval_post_call_gate_entry(  # noqa: PLR0913
    gate: Mapping[str, Any],
    delta: Mapping[str, Any],
    new_state: Mapping[str, Any],
    *,
    delta_text: str,
    failures: Sequence[Mapping[str, Any]],
    base_dir: Path,
) -> tuple[list[str], str | None]:
    """Evaluate one active post_call catalog gate entry."""
    gate_type = str(gate.get("gate_type", ""))
    check_id = str(gate.get("check_id", "unknown"))
    if gate_type == "regex_exclusion":
        return (_eval_regex_rule(gate, delta_text), None)
    if gate_type == "schema_validation":
        schema_ref = str(gate.get("schema_ref", ""))
        if _matches_target_scope(gate, POST_CALL_STEP_SCOPES):
            return (_eval_schema_rule(gate, delta, base_dir), None)
        if (
            _matches_target_scope(gate, POST_CALL_LEDGER_SCOPES)
            and "step_decision" not in schema_ref
        ):
            return (_eval_schema_rule(gate, new_state, base_dir), None)
        return ([], None)
    if gate_type == "python_check":
        return _eval_post_call_python_check(check_id, delta, delta_text, failures)
    return ([], None)


def _check_core_post_call(
    delta: Any,
    new_state: Mapping[str, Any] | None,
    gates_by_id: Mapping[str, Mapping[str, Any]],
    failures_by_id: Mapping[str, Mapping[str, Any]],
) -> GateEvaluationResult | None:
    """Run locked core step-decision and Ledger schema invariants."""
    decision_outcome = evaluate_step_decision(delta)
    if decision_outcome["status"] != "valid":
        reason = str(decision_outcome["reason"])
        gate_id, failure_id = _classify_core_post_call_reason(reason)
        return _build_blocked_result(
            reason=reason,
            gate_id=gate_id,
            failure_id=failure_id,
            gates_by_id=gates_by_id,
            failures_by_id=failures_by_id,
        )

    if new_state is None:
        return _build_blocked_result(
            reason="ledger validation failed: candidate state unavailable",
            gate_id="structural_validator",
            failure_id="schema_extra_field",
            gates_by_id=gates_by_id,
            failures_by_id=failures_by_id,
        )

    ledger_errors = validate_ledger_state(new_state)
    if ledger_errors:
        return _build_blocked_result(
            reason=f"ledger validation failed: {ledger_errors}",
            gate_id="structural_validator",
            failure_id="schema_extra_field",
            gates_by_id=gates_by_id,
            failures_by_id=failures_by_id,
        )
    secret_hits = scan_text_for_secrets(_flatten_payload_text(delta))
    if secret_hits:
        return _build_blocked_result(
            reason=f"unredacted secret in step_decision: {secret_hits}",
            gate_id="runtime_secret_redaction_gate",
            failure_id="secret_leak_detected",
            gates_by_id=gates_by_id,
            failures_by_id=failures_by_id,
        )
    pii_hits = scan_text_for_pii(_flatten_payload_text(delta))
    if pii_hits:
        return _build_blocked_result(
            reason=f"unredacted pii in step_decision: {pii_hits}",
            gate_id="runtime_secret_redaction_gate",
            failure_id="pii_leak_detected",
            gates_by_id=gates_by_id,
            failures_by_id=failures_by_id,
        )
    return None


def _run_post_call_dynamic_gates(  # noqa: PLR0913
    gates: Sequence[Mapping[str, Any]],
    delta: Mapping[str, Any],
    new_state: Mapping[str, Any],
    delta_text: str,
    failures: Sequence[Mapping[str, Any]],
    *,
    gates_by_id: Mapping[str, Mapping[str, Any]],
    failures_by_id: Mapping[str, Mapping[str, Any]],
    base_dir: Path,
) -> tuple[GateEvaluationResult | None, list[str]]:
    """Evaluate active post_call catalog gates against delta and candidate Ledger."""
    warnings: list[str] = []
    post_targets = POST_CALL_STEP_SCOPES | POST_CALL_LEDGER_SCOPES
    for gate in gates:
        if not _matches_target_scope(gate, post_targets):
            continue
        hits, detected_failure = _eval_post_call_gate_entry(
            gate,
            delta,
            new_state,
            delta_text=delta_text,
            failures=failures,
            base_dir=base_dir,
        )
        if not hits:
            continue
        check_id = str(gate["check_id"])
        message = f"post-call gate {check_id} blocked: {hits}"
        if gate.get("blocking", True) is False:
            warnings.append(message)
            continue
        blocked = _build_blocked_result(
            reason=message,
            gate_id=check_id,
            failure_id=detected_failure,
            gates_by_id=gates_by_id,
            failures_by_id=failures_by_id,
            warnings=warnings,
        )
        return blocked, warnings
    return None, warnings


def _check_post_call_failures(  # noqa: PLR0913
    failures: Sequence[Mapping[str, Any]],
    delta: Mapping[str, Any],
    delta_text: str,
    *,
    gates_by_id: Mapping[str, Mapping[str, Any]],
    failures_by_id: Mapping[str, Mapping[str, Any]],
    warnings: Sequence[str],
) -> GateEvaluationResult | None:
    """Evaluate active Failure catalog rules against ``delta``."""
    for rule in failures:
        if (
            rule.get("status") == "active"
            and isinstance(rule.get("check_type"), str)
            and _eval_failure_rule(rule, delta, delta_text)
        ):
            fid = str(rule["failure_id"])
            return _build_blocked_result(
                reason=f"post-call failure safeguard triggered: {fid}",
                gate_id="failure_mode_safeguard_check",
                failure_id=fid,
                gates_by_id=gates_by_id,
                failures_by_id=failures_by_id,
                warnings=warnings,
            )
    return None


def evaluate_post_call_catalog_gates(  # noqa: PLR0913
    delta: Any,
    new_state: Mapping[str, Any] | None,
    *,
    harness_id: str,
    gates_path: Path = GATES_CATALOG_PATH,
    failures_path: Path = FAILURES_CATALOG_PATH,
    base_dir: Path = Path("."),
) -> GateEvaluationResult:
    """Evaluate core invariants plus active post_call catalog gates and failure safeguards."""
    gates, gate_errors = load_runtime_gates(
        gates_path,
        execution_phase="post_call",
        harness_id=harness_id,
    )
    failures, failure_errors = load_runtime_failures(failures_path)
    if gate_errors or failure_errors:
        all_errors = "; ".join(gate_errors + failure_errors)
        return GateEvaluationResult(
            blocked=True,
            reason=f"post-call catalog load failed: {all_errors}",
            gate_id="catalog_integrity_check",
            failure_ids=["schema_extra_field"],
        )

    gates_by_id = {str(g["check_id"]): g for g in gates}
    failures_by_id = {str(f["failure_id"]): f for f in failures}

    core_block = _check_core_post_call(delta, new_state, gates_by_id, failures_by_id)
    if core_block is not None:
        return core_block

    assert isinstance(delta, Mapping)
    assert new_state is not None
    delta_text = _flatten_payload_text(delta)
    gate_block, warnings = _run_post_call_dynamic_gates(
        gates,
        delta,
        new_state,
        delta_text,
        failures,
        gates_by_id=gates_by_id,
        failures_by_id=failures_by_id,
        base_dir=base_dir,
    )
    if gate_block is not None:
        return gate_block

    failure_block = _check_post_call_failures(
        failures,
        delta,
        delta_text,
        gates_by_id=gates_by_id,
        failures_by_id=failures_by_id,
        warnings=warnings,
    )
    if failure_block is not None:
        return failure_block
    return GateEvaluationResult(blocked=False, warnings=warnings)


def _extract_approval_config(profile: Mapping[str, Any]) -> tuple[str, set[str], str | None]:
    """Extract normalized (mode, trigger_conditions, approver_role) from catalog profile data."""
    policy = profile.get("approval_policy")
    if isinstance(policy, Mapping):
        mode = str(policy.get("mode", "always")).strip().lower()
        raw_triggers = policy.get("trigger_conditions", [])
        triggers = (
            {str(item).strip() for item in raw_triggers if isinstance(item, str) and item.strip()}
            if isinstance(raw_triggers, list)
            else set()
        )
        raw_role = policy.get("approver_role")
        role = raw_role.strip() if isinstance(raw_role, str) and raw_role.strip() else None
        return mode, triggers, role

    stop_conditions = profile.get("stop_conditions", [])
    has_stop_gate = isinstance(stop_conditions, list) and (
        "human_approval_required" in stop_conditions
    )
    if profile.get("human_approval_gate") is True and has_stop_gate:
        return "always", {"state_commit", "high_stakes"}, None
    if profile.get("human_approval_gate") is True:
        return "on_high_stakes", {"high_stakes"}, None
    return "none", set(), None


def _collect_approval_triggers(
    goal: Mapping[str, Any] | None,
    complexity: str,
    runtime_triggers: Sequence[str],
) -> set[str]:
    """Collect active trigger tokens from runtime events, goal mutation_triggers, and complexity."""
    triggers = {item.strip() for item in runtime_triggers if isinstance(item, str) and item.strip()}
    if isinstance(goal, Mapping):
        raw_mutation = goal.get("mutation_triggers")
        if isinstance(raw_mutation, list):
            triggers.update(
                item.strip() for item in raw_mutation if isinstance(item, str) and item.strip()
            )
    if complexity == "high_stakes":
        triggers.add("high_stakes")
    return triggers


def _evaluate_approval_mode(
    mode: str,
    *,
    complexity: str,
    explicit_request: bool,
    matched: Sequence[str],
) -> tuple[bool, str]:
    """Evaluate required boolean and reason string for a normalized approval_policy mode."""
    result: tuple[bool, str]
    if mode not in VALID_APPROVAL_MODES:
        result = (True, f"fail-closed on unrecognized approval_policy mode: {mode}")
    elif mode == "always":
        result = (True, "approval_policy mode always requires human approval")
    elif mode == "on_high_stakes":
        required = complexity == "high_stakes" or explicit_request or bool(matched)
        result = (
            required,
            "approval_policy mode on_high_stakes matched" if required else "deferred",
        )
    elif mode == "on_mutation":
        if matched:
            result = (True, f"approval_policy mode on_mutation matched triggers {list(matched)}")
        elif explicit_request:
            result = (True, "explicit require_human_approval requested")
        else:
            result = (False, "approval_policy mode on_mutation inactive")
    elif explicit_request:
        result = (True, "explicit require_human_approval requested")
    else:
        result = (False, "approval_policy mode none")
    return result


def evaluate_approval_policy(
    profile: Mapping[str, Any],
    goal: Mapping[str, Any] | None = None,
    *,
    runtime_triggers: Sequence[str] = (),
) -> dict[str, Any]:
    """Declaratively evaluate approval_policy from catalog fields without harness-name branches."""
    mode, trigger_conditions, approver_role = _extract_approval_config(profile)
    complexity = (
        str(goal.get("complexity", "standard")).strip().lower()
        if isinstance(goal, Mapping)
        else "standard"
    )
    explicit_request = isinstance(goal, Mapping) and goal.get("require_human_approval") is True
    candidate_triggers = _collect_approval_triggers(goal, complexity, runtime_triggers)
    matched = sorted(candidate_triggers & trigger_conditions)
    required, reason = _evaluate_approval_mode(
        mode,
        complexity=complexity,
        explicit_request=explicit_request,
        matched=matched,
    )
    return {
        "required": required,
        "mode": mode,
        "approver_role": approver_role,
        "matched_triggers": matched,
        "reason": reason,
    }


def resolve_resilience_policy(
    profile: Mapping[str, Any],
    policies: Mapping[str, Mapping[str, Any]],
    *,
    explicit_policy_id: str | None = None,
    failure_policy_id: str | None = None,
) -> dict[str, Any]:
    """Resolve the active resilience policy from explicit override, failure link, or profile."""
    if explicit_policy_id and explicit_policy_id in policies:
        return dict(policies[explicit_policy_id])
    if failure_policy_id and failure_policy_id in policies:
        candidate = policies[failure_policy_id]
        if candidate.get("status") == "active":
            return dict(candidate)
    default_id = profile.get("default_resilience_policy_id")
    if isinstance(default_id, str) and default_id.strip() in policies:
        return dict(policies[default_id.strip()])
    return dict(DEFAULT_RESILIENCE_POLICY)


def _extract_retry_triggers(policy: Mapping[str, Any]) -> set[str]:
    """Return normalized non-blank retry trigger tokens declared on a resilience policy."""
    raw_triggers = policy.get("retry_triggers")
    if not isinstance(raw_triggers, list):
        return set()
    return {str(item).strip() for item in raw_triggers if isinstance(item, str) and item.strip()}


def lookup_failure_metadata(
    failure_id: str,
    failures_path: Path = FAILURES_CATALOG_PATH,
) -> dict[str, Any]:
    """Look up catalog rl_penalty, retryable flag, and resilience_policy_id for ``failure_id``."""
    failures, _errors = load_runtime_failures(failures_path)
    for entry in failures:
        if str(entry.get("failure_id", "")).strip() == failure_id:
            penalty = _extract_penalty(entry, "rl_penalty")
            raw_policy = entry.get("resilience_policy_id")
            policy_id = (
                raw_policy.strip() if isinstance(raw_policy, str) and raw_policy.strip() else None
            )
            return {
                "found": True,
                "rl_penalty": penalty,
                "retryable": entry.get("retryable") is True,
                "resilience_policy_id": policy_id,
                "recovery_action": str(entry.get("recovery_action", "block_step")),
            }
    return {
        "found": False,
        "rl_penalty": None,
        "retryable": False,
        "resilience_policy_id": None,
        "recovery_action": "block_step",
    }


def should_retry_failure(
    policy: Mapping[str, Any],
    *,
    stage_name: str,
    failure_ids: Sequence[str],
    gate_id: str | None,
    retryable: bool,
) -> bool:
    """Return True when a failed stage qualifies for bounded retry under ``policy``."""
    max_retries = int(policy.get("max_retries", 0))
    if max_retries <= 0 or stage_name not in {
        "invoke_handler",
        "post_call_gates",
        "adversarial_review",
    }:
        return False
    if stage_name in {"invoke_handler", "post_call_gates"} and not retryable:
        return False
    triggers = _extract_retry_triggers(policy)
    if "*" in triggers or (gate_id and gate_id in triggers):
        return True
    if any(fid in triggers for fid in failure_ids):
        return True
    stage_trigger = (
        "adversarial_challenge_failed"
        if stage_name == "adversarial_review"
        else ("model_unavailable" if stage_name == "invoke_handler" else "schema_validation_failed")
    )
    return stage_trigger in triggers


def _route_unavailability_guidance(
    routing_decision: Mapping[str, Any] | None,
    failure_ids: Sequence[str],
) -> str | None:
    """Extract redacted routing guidance when zero model slots were eligible."""
    if not isinstance(routing_decision, Mapping):
        return None
    route_guidance = routing_decision.get("user_guidance")
    if (
        isinstance(route_guidance, str)
        and route_guidance.strip()
        and routing_decision.get("selected_model_id") is None
        and any(fid in {"rate_limit_exceeded", "model_unavailable"} for fid in failure_ids)
    ):
        return redact_sensitive_text(route_guidance.strip(), redact_pii=True)
    return None


def build_plain_english_guidance(  # noqa: PLR0913
    *,
    stage_error: str,
    failure_ids: Sequence[str] = (),
    circuit_breaker_tripped: bool = False,
    explicit_guidance: str | None = None,
    routing_decision: Mapping[str, Any] | None = None,
) -> str:
    """Build concise, affirmative, redacted plain-English guidance for a blocked step."""
    route_msg = _route_unavailability_guidance(routing_decision, failure_ids)
    if isinstance(explicit_guidance, str) and explicit_guidance.strip():
        message = redact_sensitive_text(explicit_guidance.strip(), redact_pii=True)
    elif route_msg is not None:
        message = route_msg
    elif circuit_breaker_tripped:
        message = (
            "Automatic retries halted cleanly after repeated failures while preserving the disk "
            "Ledger intact. Inspect the captured roadblock record, verify local or routed model "
            "availability, and retry once the underlying issue is resolved."
        )
    elif "human_approval_required" in stage_error:
        message = (
            "Explicit human approval is required ahead of committing this change. Review the "
            "proposed step delta and approve or adjust the request to continue."
        )
    elif "rate_limit_exceeded" in failure_ids:
        message = (
            "The selected model slot reached its rate or quota ceiling. Wait for quota cooldown, "
            "switch to a local slot in catalogs/models.json, or adjust budget limits."
        )
    elif "provider_timeout" in failure_ids or "model_unavailable" in failure_ids:
        message = (
            "The selected model endpoint is offline, unreachable, or timed out while keeping "
            "the disk Ledger intact. Start a local inference runtime or choose another reachable "
            "slot in catalogs/models.json."
        )
    else:
        message = (
            "A deterministic safety or schema gate blocked this microstep while preserving the "
            "disk Ledger intact. Review the blocked reason and roadblock record, adjust the "
            "input or catalog configuration, and rerun."
        )
    return message


def compute_backoff_ms(policy: Mapping[str, Any], retry_attempt: int) -> int:
    """Compute a deterministic retry delay in milliseconds from resilience policy settings."""
    strategy = str(policy.get("backoff_strategy", "none")).strip().lower()
    base = max(0, int(policy.get("base_delay_ms", 0)))
    if strategy == "none" or base == 0 or retry_attempt < 1:
        return 0
    if strategy == "fixed":
        return base
    return int(base * (2 ** (retry_attempt - 1)))


def resolve_pacing_mode(
    policy: Mapping[str, Any] | None = None,
    *,
    goal: Mapping[str, Any] | None = None,
    explicit_mode: str | None = None,
) -> tuple[str | None, str | None]:
    """Resolve retry pacing mode from explicit override, goal_context, or resilience catalog."""
    requested = _non_blank_str(explicit_mode)
    if requested is None and isinstance(goal, Mapping):
        requested = _non_blank_str(goal.get("pacing_mode"))
    if requested is None and isinstance(policy, Mapping):
        requested = _non_blank_str(policy.get("pacing_mode"))
    active_mode = (requested or "schedule_only").lower()
    if active_mode not in VALID_PACING_MODES:
        return (
            None,
            f"pacing_mode {active_mode!r} outside allowed modes {sorted(VALID_PACING_MODES)}",
        )
    return active_mode, None


def _non_negative_int_or_default(value: Any, default: int) -> int:
    """Return non-negative integer ``value`` (excluding booleans) or ``default``."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return default


def resolve_usage_update_policy(
    policy: Mapping[str, Any] | None = None,
    *,
    goal: Mapping[str, Any] | None = None,
    explicit_mode: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve live ``usage_snapshot`` update policy from override, goal, or resilience catalog."""
    raw_block = policy.get("usage_update_policy") if isinstance(policy, Mapping) else None
    base: Mapping[str, Any] = (
        raw_block if isinstance(raw_block, Mapping) else DEFAULT_USAGE_UPDATE_POLICY
    )
    catalog_mode = (_non_blank_str(base.get("mode")) or "none").lower()
    requested = _non_blank_str(explicit_mode)
    if requested is None and isinstance(goal, Mapping):
        requested = _non_blank_str(goal.get("usage_update_mode"))
    active_mode = (requested or catalog_mode).lower()
    if active_mode not in VALID_USAGE_UPDATE_MODES:
        return (
            None,
            f"usage_update_mode {active_mode!r} outside allowed modes "
            f"{sorted(VALID_USAGE_UPDATE_MODES)}",
        )

    rl_default = DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS if active_mode != "none" else 0
    off_default = DEFAULT_OFFLINE_COOLDOWN_SECONDS if active_mode != "none" else 0
    raw_rl = _non_negative_int_or_default(base.get("rate_limit_cooldown_seconds"), rl_default)
    raw_off = _non_negative_int_or_default(base.get("offline_cooldown_seconds"), off_default)
    if active_mode != "none" and catalog_mode == "none" and raw_rl == 0 and raw_off == 0:
        raw_rl = DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS
        raw_off = DEFAULT_OFFLINE_COOLDOWN_SECONDS
    mark_degraded = bool(
        base.get("mark_degraded_on_timeout", active_mode != "none" and catalog_mode == "none")
    )
    return (
        {
            "mode": active_mode,
            "rate_limit_cooldown_seconds": raw_rl,
            "offline_cooldown_seconds": raw_off,
            "mark_degraded_on_timeout": mark_degraded,
        },
        None,
    )


def apply_retry_pacing(
    delay_ms: int,
    *,
    pacing_mode: str,
    sleep_fn: Callable[[float], None] | None = None,
) -> int:
    """Invoke ``sleep_fn`` (or ``time.sleep``) strictly when ``pacing_mode`` is sleep_enabled."""
    bounded_ms = max(0, int(delay_ms))
    if pacing_mode == "sleep_enabled" and bounded_ms > 0:
        sleeper = time.sleep if sleep_fn is None else sleep_fn
        sleeper(bounded_ms / 1000.0)
        return bounded_ms
    return 0


def redact_secret_text(text: str) -> str:
    """Redact known credential patterns from arbitrary text."""
    cleaned = text
    for _label, pattern in SECRET_PATTERNS:
        cleaned = re.sub(pattern, "[REDACTED]", cleaned)
    return cleaned


def redact_pii_text(text: str) -> str:
    """Redact known PII patterns from arbitrary text."""
    cleaned = text
    for _label, pattern in PII_PATTERNS:
        cleaned = re.sub(pattern, "[REDACTED_PII]", cleaned)
    return cleaned


def redact_sensitive_text(text: str, *, redact_pii: bool = True) -> str:
    """Redact credentials and optional PII patterns from ``text``."""
    cleaned = redact_secret_text(text)
    return redact_pii_text(cleaned) if redact_pii else cleaned


def redact_payload_values(payload: Any, *, redact_pii: bool = True) -> Any:
    """Recursively redact strings in nested mappings and lists without mutating input."""
    if isinstance(payload, str):
        return redact_sensitive_text(payload, redact_pii=redact_pii)
    if isinstance(payload, Mapping):
        return {
            key: redact_payload_values(val, redact_pii=redact_pii) for key, val in payload.items()
        }
    if isinstance(payload, list):
        return [redact_payload_values(item, redact_pii=redact_pii) for item in payload]
    return payload


def scan_payload_sensitive_data(payload: Any, *, check_pii: bool = True) -> list[str]:
    """Return unredacted secret and optional PII labels found anywhere inside ``payload``."""
    text = _flatten_payload_text(payload)
    hits = [f"secret:{label}" for label in scan_text_for_secrets(text)]
    if check_pii:
        hits.extend(f"pii:{label}" for label in scan_text_for_pii(text))
    return hits


def verify_telemetry_redaction(
    record: Mapping[str, Any],
    *,
    check_pii: bool = True,
) -> list[str]:
    """Verify an emitted telemetry payload is free of unredacted secrets and PII."""
    return scan_payload_sensitive_data(record, check_pii=check_pii)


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


def resolve_telemetry_redact_pii(
    profile: Mapping[str, Any],
    telemetry_catalog: Mapping[str, Mapping[str, Any]],
) -> bool:
    """Resolve fail-closed ``redact_pii`` policy from ``catalogs/telemetry.json``."""
    default_id = _non_blank_str(profile.get("default_telemetry_id"))
    if default_id is not None and default_id in telemetry_catalog:
        return bool(telemetry_catalog[default_id].get("redact_pii", True))
    return True


def _redact_summary(summary: str) -> str:
    """Redact any secret or PII patterns and bound summary length cleanly."""
    cleaned = redact_sensitive_text(" ".join(summary.split()).strip(), redact_pii=True)
    if not cleaned:
        return "Blocked microstep surfaced for deterministic review."
    if len(cleaned) <= MAX_ROADBLOCK_SUMMARY_CHARS:
        return cleaned
    return f"{cleaned[: MAX_ROADBLOCK_SUMMARY_CHARS - 3]}..."


def resolve_roadblock_persistence_policy(
    profile: Mapping[str, Any],
    *,
    goal: Mapping[str, Any] | None = None,
    explicit_mode: str | None = None,
    explicit_log_path: Path | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve selectable roadblock persistence mode and bounds from catalog policy."""
    raw_policy = profile.get("roadblock_persistence_policy")
    policy_map: Mapping[str, Any] = raw_policy if isinstance(raw_policy, Mapping) else {}
    raw_available = policy_map.get("available_modes")
    available = (
        [
            str(item).strip()
            for item in raw_available
            if isinstance(item, str) and item.strip() in VALID_ROADBLOCK_PERSISTENCE_MODES
        ]
        if isinstance(raw_available, list) and raw_available
        else sorted(VALID_ROADBLOCK_PERSISTENCE_MODES)
    )
    default_mode = _non_blank_str(policy_map.get("mode")) or "ledger_embedded"
    requested = _non_blank_str(explicit_mode)
    if requested is None and isinstance(goal, Mapping):
        requested = _non_blank_str(goal.get("roadblock_persistence_mode"))
    active_mode = requested or default_mode
    if active_mode not in VALID_ROADBLOCK_PERSISTENCE_MODES or active_mode not in available:
        return (
            None,
            f"roadblock_persistence_mode {active_mode!r} outside allowed modes {available}",
        )

    raw_max = policy_map.get("max_ledger_entries", MAX_LEDGER_ROADBLOCKS)
    max_entries = (
        int(raw_max)
        if isinstance(raw_max, int) and not isinstance(raw_max, bool) and raw_max >= 1
        else MAX_LEDGER_ROADBLOCKS
    )
    companion_ref = (
        str(explicit_log_path)
        if explicit_log_path is not None
        else (_non_blank_str(policy_map.get("companion_log_path")) or "roadblocks.jsonl")
    )
    return (
        {
            "mode": active_mode,
            "available_modes": available,
            "max_ledger_entries": max_entries,
            "companion_log_path": companion_ref,
            "redact_secrets": bool(policy_map.get("redact_secrets", True)),
        },
        None,
    )


def append_roadblock_to_jsonl(log_path: Path, record: Mapping[str, Any]) -> None:
    """Append one redacted schema-valid ``roadblock_record`` JSON line to disk."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(record), sort_keys=True) + "\n"
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(line)


def apply_roadblock_persistence_to_ledger(
    state: Mapping[str, Any],
    roadblocks: Sequence[Mapping[str, Any]],
    *,
    policy: Mapping[str, Any],
    log_ref: str | None = None,
) -> dict[str, Any]:
    """Apply catalog-selected roadblock persistence mode to a candidate Ledger copy."""
    if not roadblocks:
        return dict(state)
    mode = str(policy.get("mode", "ledger_embedded"))
    max_entries = int(policy.get("max_ledger_entries", MAX_LEDGER_ROADBLOCKS))
    updated = dict(state)
    if mode in {"ledger_embedded", "dual_ledger_and_jsonl"}:
        for record in roadblocks:
            updated = record_roadblock_in_ledger(updated, record, max_entries=max_entries)
    if mode in {"companion_jsonl", "dual_ledger_and_jsonl"} and log_ref:
        updated["roadblocks_log_ref"] = log_ref
    return updated


def build_roadblock_record(  # noqa: PLR0913
    *,
    source: str,
    harness_id: str,
    step_name: str,
    stage: str,
    summary: str,
    gate_id: str | None = None,
    failure_id: str | None = None,
    occurrence_count: int = 1,
    ratchet_status: str = "captured",
    attempt_count: int | None = None,
    attempted_models: Sequence[str] = (),
    pacing_mode: str | None = None,
    usage_update_mode: str | None = None,
    total_tokens: int | None = None,
) -> dict[str, Any]:
    """Construct a schema-valid, redacted ``roadblock_record`` payload."""
    normalized_source = source if source in VALID_ROADBLOCK_SOURCES else "post_call_gate"
    redacted_step = redact_sensitive_text(step_name.strip(), redact_pii=True) or "unknown"
    redacted_summary = _redact_summary(summary)
    fingerprint_basis = "|".join(
        [
            normalized_source,
            harness_id.strip(),
            redacted_step,
            stage.strip(),
            gate_id or "",
            failure_id or "",
            redacted_summary.lower(),
        ]
    )
    digest = sha256(fingerprint_basis.encode("utf-8")).hexdigest()
    record: dict[str, Any] = {
        "roadblock_id": f"rb-{digest[:12]}",
        "captured_at_utc": _utc_now_iso(),
        "source": normalized_source,
        "harness_id": harness_id.strip() or "unknown",
        "step_name": redacted_step,
        "stage": stage.strip() or "unknown",
        "gate_id": gate_id.strip() if isinstance(gate_id, str) and gate_id.strip() else None,
        "failure_id": (
            failure_id.strip() if isinstance(failure_id, str) and failure_id.strip() else None
        ),
        "disagreement_summary": redacted_summary,
        "payload_fingerprint": f"sha256:{digest[:16]}",
        "occurrence_count": max(1, int(occurrence_count)),
        "ratchet_status": ratchet_status,
        "schema_maturity": "provisional",
    }
    _attach_optional_roadblock_metrics(
        record,
        attempt_count=attempt_count,
        attempted_models=attempted_models,
        pacing_mode=pacing_mode,
        usage_update_mode=usage_update_mode,
        total_tokens=total_tokens,
    )
    return record


def _attach_optional_roadblock_metrics(  # noqa: PLR0913
    record: dict[str, Any],
    *,
    attempt_count: int | None,
    attempted_models: Sequence[str],
    pacing_mode: str | None,
    usage_update_mode: str | None,
    total_tokens: int | None,
) -> None:
    """Attach optional provisional retry, routing, and token fields onto a roadblock record."""
    if (
        isinstance(attempt_count, int)
        and not isinstance(attempt_count, bool)
        and attempt_count >= 1
    ):
        record["attempt_count"] = attempt_count
    cleaned_models = _clean_string_list(attempted_models, deduplicate=True)
    if cleaned_models:
        record["attempted_models"] = cleaned_models
    if _non_blank_str(pacing_mode) in VALID_PACING_MODES:
        record["pacing_mode"] = _non_blank_str(pacing_mode)
    if _non_blank_str(usage_update_mode) in VALID_USAGE_UPDATE_MODES:
        record["usage_update_mode"] = _non_blank_str(usage_update_mode)
    if isinstance(total_tokens, int) and not isinstance(total_tokens, bool) and total_tokens >= 0:
        record["total_tokens"] = total_tokens


def to_ledger_roadblock_summary(record: Mapping[str, Any]) -> dict[str, Any]:
    """Project a full ``roadblock_record`` into a compact ``ledger['roadblocks']`` summary."""
    return {
        "roadblock_id": str(record["roadblock_id"]),
        "stage": str(record["stage"]),
        "gate_id": record.get("gate_id"),
        "failure_id": record.get("failure_id"),
        "summary": str(record["disagreement_summary"]),
        "ratchet_status": str(record.get("ratchet_status", "captured")),
    }


def record_roadblock_in_ledger(
    state: Mapping[str, Any],
    record: Mapping[str, Any],
    *,
    max_entries: int = MAX_LEDGER_ROADBLOCKS,
) -> dict[str, Any]:
    """Return an updated Ledger copy with deduplicated, bounded ``roadblocks`` summaries."""
    limit = max(1, int(max_entries))
    existing = state.get("roadblocks")
    entries: list[dict[str, Any]] = (
        [dict(item) for item in existing if isinstance(item, Mapping)]
        if isinstance(existing, list)
        else []
    )
    compact = to_ledger_roadblock_summary(record)
    target_id = compact["roadblock_id"]
    deduped = [item for item in entries if item.get("roadblock_id") != target_id]
    deduped.append(compact)
    return {
        **state,
        "roadblocks": deduped[-limit:],
    }


def normalize_goal_complexity(goal: Mapping[str, Any] | None) -> str:
    """Normalize goal complexity into the strict rl_trajectory_record enum."""
    raw = (
        str(goal.get("complexity", "standard")).strip().lower()
        if isinstance(goal, Mapping)
        else "standard"
    )
    return raw if raw in VALID_GOAL_COMPLEXITIES else "standard"


def _non_blank_str(value: Any) -> str | None:
    """Return stripped non-blank string or None."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _clean_string_list(values: Sequence[str], *, deduplicate: bool = False) -> list[str]:
    """Return non-empty strings from ``values`` with optional order-preserving deduplication."""
    items = list(dict.fromkeys(values)) if deduplicate else list(values)
    return [str(item) for item in items if str(item)]


VALID_DELEGATION_TIERS: frozenset[str] = frozenset(
    {"routine_local", "standard_balanced", "complex_reasoning", "extended_synthesis"}
)


def _attach_comparative_telemetry(  # noqa: PLR0913
    event: dict[str, Any],
    *,
    input_tokens: int | None,
    output_tokens: int | None,
    attempt_count: int | None,
    attempted_models: Sequence[str],
    pacing_mode: str | None,
    sleep_applied_ms: int | None,
    usage_update_mode: str | None,
    usage_updates_applied: int | None,
    selected_delegation_tier: str | None = None,
) -> None:
    """Attach optional token, retry, pacing, delegation, and usage-update telemetry cleanly."""
    clean_tier = _non_blank_str(selected_delegation_tier)
    if clean_tier in VALID_DELEGATION_TIERS:
        event["selected_delegation_tier"] = clean_tier
    if input_tokens is not None or output_tokens is not None:
        in_tok = _non_negative_int_or_default(input_tokens, 0)
        out_tok = _non_negative_int_or_default(output_tokens, 0)
        event["input_tokens"] = in_tok
        event["output_tokens"] = out_tok
        event["total_tokens"] = in_tok + out_tok
    if (
        isinstance(attempt_count, int)
        and not isinstance(attempt_count, bool)
        and attempt_count >= 1
    ):
        event["attempt_count"] = attempt_count
    cleaned_models = _clean_string_list(attempted_models, deduplicate=True)
    if cleaned_models:
        event["attempted_models"] = cleaned_models
    if _non_blank_str(pacing_mode) in VALID_PACING_MODES:
        event["pacing_mode"] = _non_blank_str(pacing_mode)
    if sleep_applied_ms is not None:
        event["sleep_applied_ms"] = _non_negative_int_or_default(sleep_applied_ms, 0)
    if _non_blank_str(usage_update_mode) in VALID_USAGE_UPDATE_MODES:
        event["usage_update_mode"] = _non_blank_str(usage_update_mode)
    if usage_updates_applied is not None:
        event["usage_updates_applied"] = _non_negative_int_or_default(usage_updates_applied, 0)


def build_trajectory_record(  # noqa: PLR0913
    *,
    profile: Mapping[str, Any],
    step_name: str,
    phase_before: str | None,
    phase_after: str | None,
    status: str,
    reward_signal: float,
    goal: Mapping[str, Any] | None = None,
    stages_executed: Sequence[str] = (),
    failure_ids: Sequence[str] = (),
    latency_ms: int = 0,
    episode_id: str | None = None,
    step_index: int | None = None,
    router_id: str | None = None,
    selected_model_id: str | None = None,
    selected_delegation_tier: str | None = None,
    propensity_score: float | None = None,
    estimated_cost_usd: float = 0.0,
    input_format_id: str | None = None,
    loop_topology_id: str | None = None,
    roadblock_persistence_mode: str | None = None,
    shadow_evaluation: Mapping[str, Any] | None = None,
    redact_pii: bool = True,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    attempt_count: int | None = None,
    attempted_models: Sequence[str] = (),
    pacing_mode: str | None = None,
    sleep_applied_ms: int | None = None,
    usage_update_mode: str | None = None,
    usage_updates_applied: int | None = None,
) -> dict[str, Any]:
    """Construct a schema-valid, redacted ``rl_trajectory_record`` for any step outcome."""
    rl_tuning = profile.get("rl_tuning")
    policy_mode = (
        str(rl_tuning.get("policy_mode", "deterministic_only"))
        if isinstance(rl_tuning, Mapping)
        else "deterministic_only"
    )
    event: dict[str, Any] = {
        "harness_id": str(profile["harness_id"]),
        "step_name": redact_sensitive_text(step_name, redact_pii=redact_pii),
        "phase_before": _non_blank_str(phase_before),
        "phase_after": _non_blank_str(phase_after),
        "status": status,
        "reward_signal": float(reward_signal),
        "goal_complexity": normalize_goal_complexity(goal),
        "timestamp_utc": _utc_now_iso(),
        "policy_mode": policy_mode,
        "selected_model_id": _non_blank_str(selected_model_id),
        "stages_executed": _clean_string_list(stages_executed),
        "failure_ids": _clean_string_list(failure_ids, deduplicate=True),
        "latency_ms": max(0, int(latency_ms)),
        "estimated_cost_usd": max(0.0, float(estimated_cost_usd)),
    }
    effective_router = _non_blank_str(router_id) or _non_blank_str(profile.get("default_router_id"))
    if effective_router is not None:
        event["router_id"] = effective_router
    if isinstance(propensity_score, int | float) and not isinstance(propensity_score, bool):
        event["propensity_score"] = max(0.0, min(1.0, float(propensity_score)))
    if _non_blank_str(input_format_id) is not None:
        event["input_format_id"] = _non_blank_str(input_format_id)
    if _non_blank_str(loop_topology_id) is not None:
        event["loop_topology_id"] = _non_blank_str(loop_topology_id)
    if _non_blank_str(roadblock_persistence_mode) in VALID_ROADBLOCK_PERSISTENCE_MODES:
        event["roadblock_persistence_mode"] = _non_blank_str(roadblock_persistence_mode)
    if isinstance(shadow_evaluation, Mapping):
        event["shadow_evaluation"] = dict(shadow_evaluation)
    clean_episode = _non_blank_str(episode_id)
    if clean_episode is not None:
        event["episode_id"] = clean_episode
    if isinstance(step_index, int) and not isinstance(step_index, bool) and step_index >= 1:
        event["step_index"] = step_index
    _attach_comparative_telemetry(
        event,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        attempt_count=attempt_count,
        attempted_models=attempted_models,
        pacing_mode=pacing_mode,
        sleep_applied_ms=sleep_applied_ms,
        usage_update_mode=usage_update_mode,
        usage_updates_applied=usage_updates_applied,
        selected_delegation_tier=selected_delegation_tier,
    )
    return dict(redact_payload_values(event, redact_pii=redact_pii))


def _is_unit_number(value: Any) -> bool:
    """Return True when ``value`` is a non-boolean float or int in [0.0, 1.0]."""
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and 0.0 <= float(value) <= 1.0
    )


def _merge_prioritization_policy(policy: Mapping[str, Any] | None) -> dict[str, Any]:
    """Merge an optional catalog prioritization policy onto schema-valid defaults."""
    merged = dict(DEFAULT_ROADMAP_PRIORITIZATION_POLICY)
    merged["weights"] = dict(DEFAULT_ROADMAP_PRIORITIZATION_POLICY["weights"])
    if not isinstance(policy, Mapping):
        return merged
    for key, value in policy.items():
        if key == "weights" and isinstance(value, Mapping):
            merged["weights"] = dict(value)
        else:
            merged[key] = value
    return merged


def _validate_policy_weights(weights: Any) -> list[str]:
    """Verify prioritization_policy weights cover all signal keys and sum to 1.0."""
    if not isinstance(weights, Mapping):
        return ["prioritization_policy: missing or invalid 'weights' object"]
    errors: list[str] = []
    total = 0.0
    for key in PRIORITY_SIGNAL_KEYS:
        raw = weights.get(key)
        if isinstance(raw, int | float) and not isinstance(raw, bool) and 0.0 <= float(raw) <= 1.0:
            total += float(raw)
        else:
            errors.append(f"prioritization_policy.weights.{key}: expected number in [0.0, 1.0]")
    if not errors and abs(total - 1.0) > WEIGHT_SUM_TOLERANCE:
        errors.append(f"prioritization_policy.weights: weights must sum to 1.0 (got {total:.4f})")
    return errors


def _validate_slice_priority_signals(entry: Mapping[str, Any]) -> list[str]:
    """Validate optional priority_signals fields and deferred-tier alignment on one slice."""
    slice_id = str(entry.get("slice_id", "")).strip() or "<missing_slice_id>"
    signals = entry.get("priority_signals")
    if signals is None:
        return []
    if not isinstance(signals, Mapping):
        return [f"roadmap ({slice_id}): priority_signals must be an object"]
    errors: list[str] = []
    for key in PRIORITY_SIGNAL_KEYS:
        if not _is_unit_number(signals.get(key)):
            errors.append(f"roadmap ({slice_id}): priority_signals.{key} expected number in [0, 1]")
    status = str(entry.get("status", "")).strip()
    tier = str(signals.get("priority_tier", "")).strip()
    if status == "deferred" and tier != "deferred":
        errors.append(f"roadmap ({slice_id}): deferred slice requires priority_tier='deferred'")
    if status != "deferred" and tier == "deferred":
        errors.append(
            f"roadmap ({slice_id}): non-deferred slice cannot use priority_tier='deferred'"
        )
    return errors


def validate_roadmap_prioritization_policy(
    policy: Mapping[str, Any],
    slices: Sequence[Mapping[str, Any]] = (),
) -> list[str]:
    """Validate roadmap prioritization_policy weights, tie-breaker, and slice signals."""
    errors = _validate_policy_weights(policy.get("weights"))
    tie_breaker = str(policy.get("tie_breaker", "")).strip()
    if tie_breaker not in VALID_PRIORITY_TIE_BREAKERS:
        errors.append(
            f"prioritization_policy.tie_breaker {tie_breaker!r} outside "
            f"{sorted(VALID_PRIORITY_TIE_BREAKERS)}"
        )
    penalty = policy.get("dependency_blocked_penalty", 0.5)
    if (
        not isinstance(penalty, int | float)
        or isinstance(penalty, bool)
        or not (0.0 <= float(penalty) <= MAX_DEPENDENCY_BLOCKED_PENALTY)
    ):
        errors.append("prioritization_policy.dependency_blocked_penalty must be in [0.0, 2.0]")
    for entry in slices:
        if isinstance(entry, Mapping):
            errors.extend(_validate_slice_priority_signals(entry))
    return errors


def load_roadmap_prioritization_policy(
    path: Path = ROADMAP_CATALOG_PATH,
) -> tuple[dict[str, Any], list[str]]:
    """Defensively load and validate ``prioritization_policy`` from ``catalogs/roadmap.json``."""
    data, load_error = _load_json_dict(path)
    if load_error is not None or data is None:
        return _merge_prioritization_policy(None), [load_error or f"unable to load {path}"]
    raw_policy = data.get("prioritization_policy")
    if raw_policy is None:
        return _merge_prioritization_policy(None), []
    if not isinstance(raw_policy, Mapping):
        return _merge_prioritization_policy(None), [f"{path}: prioritization_policy must be object"]
    raw_slices = data.get("slices", [])
    slices = (
        [item for item in raw_slices if isinstance(item, Mapping)]
        if isinstance(raw_slices, list)
        else []
    )
    policy = _merge_prioritization_policy(raw_policy)
    return policy, validate_roadmap_prioritization_policy(policy, slices)


def _slice_dependency_state(
    slice_entry: Mapping[str, Any],
    completed_ids: set[str],
) -> tuple[bool, list[str]]:
    """Return ``(all_satisfied, unsatisfied_ids)`` for a slice's declared dependencies."""
    raw_deps = slice_entry.get("dependencies", [])
    if not isinstance(raw_deps, list):
        return True, []
    unsatisfied = [
        str(dep).strip()
        for dep in raw_deps
        if isinstance(dep, str) and dep.strip() and str(dep).strip() not in completed_ids
    ]
    return (not unsatisfied), unsatisfied


def _compute_signal_breakdown(
    signals: Mapping[str, Any],
    weights: Mapping[str, Any],
) -> tuple[float, dict[str, float]]:
    """Compute weighted raw priority score and per-signal contribution breakdown."""
    breakdown: dict[str, float] = {}
    raw_score = 0.0
    for key in PRIORITY_SIGNAL_KEYS:
        val = float(signals[key]) if _is_unit_number(signals.get(key)) else 0.5
        weight = float(weights[key]) if _is_unit_number(weights.get(key)) else 0.0
        breakdown[key] = round(val * weight, 6)
        raw_score += val * weight
    return raw_score, breakdown


def score_roadmap_slice(
    slice_entry: Mapping[str, Any],
    prioritization_policy: Mapping[str, Any] | None = None,
    *,
    completed_slice_ids: Collection[str] = (),
    catalog_index: int = 0,
    respect_dependencies: bool | None = None,
) -> dict[str, Any]:
    """Compute deterministic composite priority score for one slice from catalog signals."""
    policy = _merge_prioritization_policy(prioritization_policy)
    raw_signals = slice_entry.get("priority_signals")
    signals: Mapping[str, Any] = raw_signals if isinstance(raw_signals, Mapping) else {}
    raw_score, breakdown = _compute_signal_breakdown(signals, policy["weights"])

    completed_set = {str(item).strip() for item in completed_slice_ids if str(item).strip()}
    deps_ok, unsatisfied = _slice_dependency_state(slice_entry, completed_set)
    enforce_deps = (
        bool(policy.get("enforce_dependency_readiness", True))
        if respect_dependencies is None
        else bool(respect_dependencies)
    )
    penalty = (
        float(policy.get("dependency_blocked_penalty", 0.5))
        if (enforce_deps and not deps_ok)
        else 0.0
    )
    effective_score = max(0.0, raw_score - penalty)

    status = str(slice_entry.get("status", "planned")).strip()
    deferred_statuses = {
        str(item).strip() for item in policy.get("deferred_statuses", ["deferred"])
    }
    raw_tier = str(signals.get("priority_tier", "")).strip()
    is_deferred = status in deferred_statuses or raw_tier == "deferred"
    return {
        "slice_id": str(slice_entry.get("slice_id", "")).strip(),
        "title": str(slice_entry.get("title", "")).strip(),
        "status": status,
        "priority_tier": raw_tier or ("deferred" if is_deferred else "near_term"),
        "raw_score": round(raw_score, 6),
        "effective_score": round(effective_score, 6),
        "dependencies_satisfied": deps_ok,
        "unsatisfied_dependencies": unsatisfied,
        "deferred": is_deferred,
        "catalog_index": catalog_index,
        "signal_breakdown": breakdown,
    }


def _slice_sort_key(scored: Mapping[str, Any], tie_breaker: str) -> tuple[int, float, int | str]:
    """Build deterministic sort key placing ready non-deferred higher-scoring slices first."""
    deferred_bucket = 1 if scored["deferred"] else 0
    tie_val: int | str = (
        int(scored["catalog_index"]) if tie_breaker == "catalog_order" else str(scored["slice_id"])
    )
    return (deferred_bucket, -float(scored["effective_score"]), tie_val)


def rank_roadmap_slices(  # noqa: PLR0913
    slices: Sequence[Mapping[str, Any]],
    prioritization_policy: Mapping[str, Any] | None = None,
    *,
    completed_slice_ids: Collection[str] = (),
    include_in_progress: bool = False,
    include_deferred: bool = False,
    respect_dependencies: bool | None = None,
) -> list[dict[str, Any]]:
    """Rank forward roadmap slices dynamically from declarative catalog priority signals."""
    policy = _merge_prioritization_policy(prioritization_policy)
    allowed_statuses = {"planned"}
    if include_in_progress:
        allowed_statuses.add("in_progress")
    if include_deferred:
        allowed_statuses.update(
            str(s).strip() for s in policy.get("deferred_statuses", ["deferred"])
        )

    scored: list[dict[str, Any]] = []
    for index, entry in enumerate(slices):
        if not isinstance(entry, Mapping):
            continue
        status = str(entry.get("status", "")).strip()
        if status not in allowed_statuses:
            continue
        scored.append(
            score_roadmap_slice(
                entry,
                policy,
                completed_slice_ids=completed_slice_ids,
                catalog_index=index,
                respect_dependencies=respect_dependencies,
            )
        )

    tie_breaker = str(policy.get("tie_breaker", "slice_id_asc")).strip()
    scored.sort(key=lambda item: _slice_sort_key(item, tie_breaker))
    for rank_idx, item in enumerate(scored, start=1):
        item["rank"] = rank_idx
    return scored


def _load_roadmap_stores_for_selection(
    active_path: Path,
    comp_path: Path,
) -> tuple[list[Any], set[str], dict[str, Any], list[str]]:
    """Load forward slices, completed slice IDs, and validated prioritization policy."""
    active_data, active_err = _load_json_dict(active_path)
    comp_data, comp_err = _load_json_dict(comp_path)
    errors = [err for err in (active_err, comp_err) if err is not None]
    if errors or active_data is None or comp_data is None:
        return [], set(), {}, errors

    raw_slices = active_data.get("slices")
    raw_completed = comp_data.get("completed_slices")
    if not isinstance(raw_slices, list) or not isinstance(raw_completed, list):
        return (
            [],
            set(),
            {},
            ["roadmap catalogs require valid 'slices' and 'completed_slices' arrays"],
        )

    policy = _merge_prioritization_policy(active_data.get("prioritization_policy"))
    policy_errors = validate_roadmap_prioritization_policy(policy, raw_slices)
    if policy_errors:
        return [], set(), policy, policy_errors

    completed_ids = {
        str(item["slice_id"]).strip()
        for item in raw_completed
        if isinstance(item, Mapping) and isinstance(item.get("slice_id"), str)
    }
    return raw_slices, completed_ids, policy, []


def select_next_roadmap_slice(
    base_dir: Path = Path("."),
    *,
    roadmap_path: Path | None = None,
    completed_roadmap_path: Path | None = None,
    include_in_progress: bool = False,
    include_deferred: bool = False,
) -> dict[str, Any]:
    """Select the highest-priority open roadmap slice dynamically from disk catalogs."""
    active_path = roadmap_path or (base_dir / ROADMAP_CATALOG_PATH)
    comp_path = completed_roadmap_path or (base_dir / ROADMAP_COMPLETED_CATALOG_PATH)
    raw_slices, completed_ids, policy, errors = _load_roadmap_stores_for_selection(
        active_path, comp_path
    )
    if errors:
        return {
            "status": "error",
            "selected_slice": None,
            "ranked_slices": [],
            "deferred_slices": [],
            "policy_version": policy.get("policy_version"),
            "errors": errors,
        }

    ranked = rank_roadmap_slices(
        raw_slices,
        policy,
        completed_slice_ids=completed_ids,
        include_in_progress=include_in_progress,
        include_deferred=include_deferred,
    )
    all_with_deferred = rank_roadmap_slices(
        raw_slices,
        policy,
        completed_slice_ids=completed_ids,
        include_in_progress=False,
        include_deferred=True,
    )
    deferred_only = [item for item in all_with_deferred if item["deferred"]]
    selected = ranked[0] if ranked else None
    return {
        "status": "selected" if selected is not None else "empty",
        "selected_slice": selected,
        "ranked_slices": ranked,
        "deferred_slices": deferred_only,
        "policy_version": policy.get("policy_version"),
        "errors": [],
    }
