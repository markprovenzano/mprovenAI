"""Pre-call catalog gate and failure-safeguard evaluation."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.code_checks import scan_text_for_pii, scan_text_for_secrets
from mprovenAI.harness.gates import (
    conversation_history_hits,
    negative_framing_detector,
    projected_payload_history_hits,
    stateful_drift_detector,
)
from mprovenAI.harness.policy.constants import (
    FAILURES_CATALOG_PATH,
    GATES_CATALOG_PATH,
    PRE_CALL_FAILURE_CHECK_TYPES,
    PRE_CALL_TARGET_SCOPES,
)
from mprovenAI.harness.policy.gate_rules import (
    GateEvaluationResult,
    _build_blocked_result,
    _eval_failure_rule,
    _eval_regex_rule,
    _eval_schema_rule,
    _matches_target_scope,
)
from mprovenAI.harness.policy.loaders import load_runtime_failures, load_runtime_gates
from mprovenAI.harness.policy.support import _flatten_payload_text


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
        is_shadow = str(gate.get("rollout_mode") or "").strip() == "shadow"
        message = f"pre-call gate {check_id} blocked: {hits}"
        if is_shadow or gate.get("blocking", True) is False:
            warnings.append(f"shadow {message}" if is_shadow else message)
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
