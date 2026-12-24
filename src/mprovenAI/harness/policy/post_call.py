"""Post-call catalog gate and failure-safeguard evaluation."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.code_checks import scan_text_for_pii, scan_text_for_secrets
from mprovenAI.harness.policy.constants import (
    FAILURES_CATALOG_PATH,
    GATES_CATALOG_PATH,
    POST_CALL_LEDGER_SCOPES,
    POST_CALL_STEP_SCOPES,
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
from mprovenAI.harness.validate import evaluate_step_decision, validate_ledger_state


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
        is_shadow = str(gate.get("rollout_mode") or "").strip() == "shadow"
        message = f"post-call gate {check_id} blocked: {hits}"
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
