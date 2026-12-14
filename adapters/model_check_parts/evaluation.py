"""Deterministic gate checks, agreement classification, and metrics rollups."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from mprovenAI.harness.code_checks import scan_text_for_pii, scan_text_for_secrets
from mprovenAI.harness.gates import (
    conversation_history_hits,
    negative_framing_detector,
    stateful_drift_detector,
)
from mprovenAI.harness.validate import evaluate_step_decision

from .verdict import classify_audit_verdict

_AGREED_PHRASE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:zero|no|0)\s+(?:factual\s+|material\s+|detected\s+|concrete\s+)?"
        r"(?:mismatches?|discrepanc(?:y|ies)|omissions?|errors?|issues?|conflicts?)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:fully\s+aligned|in\s+agreement|confirmed\s+cleanly|matches\s+input)\b",
        re.IGNORECASE,
    ),
)

_DISAGREEMENT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:mismatch(?:es)?\s+(?:detected|found|identified)|disagreement|"
        r"discrepanc(?:y|ies)|contradict(?:s|ion)?|inconsisten(?:t|cy)|"
        r"hallucinat(?:ed|ion)|factual\s+error|omission\s+detected|missing\s+required)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:^|\n)\s*(?:[-*]|\d+\.)\s*(?:mismatch|discrepancy|omission|error|issue)\b",
        re.IGNORECASE,
    ),
)

_DISAGREE_STATUS_VALUES = frozenset(
    {"mismatch", "disagreement", "disagreement_flagged", "flagged", "fail", "failed", "rejected"}
)
_AGREE_STATUS_VALUES = frozenset(
    {"agreed", "agree", "ok", "aligned", "pass", "passed", "confirmed"}
)


def _safe_non_negative_int(value: Any) -> int:
    """Coerce numeric value into a non-negative integer."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int | float):
        return max(0, int(value))
    return 0


def _safe_non_negative_float(value: Any) -> float:
    """Coerce numeric value into a non-negative float."""
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, int | float):
        return max(0.0, float(value))
    return 0.0


def _extract_gate_text(report: Mapping[str, Any] | None) -> str:
    """Collect text and JSON output from a single model-check report for deterministic scanning."""
    if not isinstance(report, Mapping):
        return ""
    parts: list[str] = []
    out_text = report.get("output_text")
    if isinstance(out_text, str) and out_text:
        parts.append(out_text)
    parsed = report.get("parsed_json")
    if isinstance(parsed, Mapping):
        parts.append(json.dumps(parsed, sort_keys=True))
    return "\n".join(parts)


def _classify_step_decision_gate(reason: str) -> tuple[str, str]:
    """Map an ``evaluate_step_decision`` failure message to ``(gate_id, failure_id)``."""
    if reason.startswith("negative framing"):
        return ("negative_framing_detector", "negative_framing")
    if reason.startswith("stateful drift"):
        return ("stateful_drift_detector", "drift")
    if reason.startswith("conversation history"):
        return ("conversation_history_check", "raw_conversation_history")
    if "handoff_summary" in reason:
        return ("handoff_presence_gate", "missing_handoff")
    return ("structural_validator", "schema_extra_field")


def _evaluate_text_hygiene_gates(
    drafter_text: str,
    combined_text: str,
    *,
    enforce_positive_framing: bool,
) -> tuple[list[str], list[dict[str, str]]]:
    """Run framing, drift, history, and secret/PII deterministic gates on model text."""
    checks_run: list[str] = []
    hits: list[dict[str, str]] = []

    if enforce_positive_framing:
        checks_run.append("negative_framing_detector")
        framing_hits = negative_framing_detector(drafter_text)
        if framing_hits:
            hits.append(
                {
                    "gate_id": "negative_framing_detector",
                    "failure_id": "negative_framing",
                    "detail": f"negative framing terms detected: {framing_hits}",
                }
            )

    checks_run.append("stateful_drift_detector")
    drift_hits = stateful_drift_detector(drafter_text)
    if drift_hits:
        hits.append(
            {
                "gate_id": "stateful_drift_detector",
                "failure_id": "drift",
                "detail": f"stateful drift patterns detected: {len(drift_hits)}",
            }
        )

    checks_run.append("conversation_history_check")
    history_hits = conversation_history_hits(drafter_text)
    if history_hits:
        hits.append(
            {
                "gate_id": "conversation_history_check",
                "failure_id": "raw_conversation_history",
                "detail": f"raw conversation history markers detected: {history_hits}",
            }
        )

    checks_run.append("runtime_secret_redaction_gate")
    secret_hits = scan_text_for_secrets(combined_text)
    if secret_hits:
        hits.append(
            {
                "gate_id": "runtime_secret_redaction_gate",
                "failure_id": "secret_leak_detected",
                "detail": f"unredacted secret patterns detected: {secret_hits}",
            }
        )
    pii_hits = scan_text_for_pii(combined_text)
    if pii_hits:
        hits.append(
            {
                "gate_id": "runtime_secret_redaction_gate",
                "failure_id": "pii_leak_detected",
                "detail": f"unredacted PII patterns detected: {pii_hits}",
            }
        )
    return checks_run, hits


def _evaluate_step_decision_gate(
    drafter: Mapping[str, Any],
    *,
    expect_step_decision: bool,
) -> tuple[list[str], list[dict[str, str]]]:
    """Validate draft JSON against ``step_decision.json`` when requested or structured."""
    parsed = drafter.get("parsed_json")
    looks_like_decision = isinstance(parsed, Mapping) and (
        "phase_delta" in parsed or "handoff_summary" in parsed
    )
    if not expect_step_decision and not looks_like_decision:
        return [], []

    checks_run = ["structural_validator"]
    if not isinstance(parsed, Mapping):
        return checks_run, [
            {
                "gate_id": "structural_validator",
                "failure_id": "schema_extra_field",
                "detail": "draft output requires a JSON object matching step_decision schema",
            }
        ]

    outcome = evaluate_step_decision(dict(parsed))
    if outcome["status"] == "valid":
        return checks_run, []

    reason = str(outcome.get("reason", "step_decision validation failed"))
    gate_id, failure_id = _classify_step_decision_gate(reason)
    return checks_run, [
        {
            "gate_id": gate_id,
            "failure_id": failure_id,
            "detail": reason,
        }
    ]


def _run_extra_gate_checker(
    drafter: Mapping[str, Any],
    checker: Mapping[str, Any] | None,
    extra_gate_checker: Callable[[Mapping[str, Any]], Sequence[str]] | None,
) -> tuple[list[str], list[dict[str, str]]]:
    """Run optional caller-supplied deterministic gate callback."""
    if extra_gate_checker is None:
        return [], []
    hits = [
        {
            "gate_id": "custom_deterministic_gate",
            "failure_id": "deterministic_gate_blocked",
            "detail": str(issue).strip(),
        }
        for issue in extra_gate_checker({"drafter": drafter, "mismatch_checker": checker})
        if str(issue).strip()
    ]
    return ["custom_deterministic_gate"], hits


def evaluate_drafter_checker_gates(
    drafter: Mapping[str, Any],
    checker: Mapping[str, Any] | None,
    *,
    expect_step_decision: bool = False,
    enforce_positive_framing: bool = True,
    extra_gate_checker: Callable[[Mapping[str, Any]], Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Run zero-token deterministic gates across drafter and checker outputs."""
    drafter_text = _extract_gate_text(drafter)
    checker_text = _extract_gate_text(checker)
    combined_text = "\n".join(part for part in (drafter_text, checker_text) if part)

    checks_run, hits = _evaluate_text_hygiene_gates(
        drafter_text,
        combined_text,
        enforce_positive_framing=enforce_positive_framing,
    )
    schema_checks, schema_hits = _evaluate_step_decision_gate(
        drafter,
        expect_step_decision=expect_step_decision,
    )
    extra_checks, extra_hits = _run_extra_gate_checker(drafter, checker, extra_gate_checker)
    checks_run.extend((*schema_checks, *extra_checks))
    hits.extend((*schema_hits, *extra_hits))

    hit_gates = {item["gate_id"] for item in hits}
    failure_ids = list(dict.fromkeys(item["failure_id"] for item in hits if item.get("failure_id")))
    pass_count = sum(1 for check_id in checks_run if check_id not in hit_gates)
    return {
        "passed": len(hits) == 0,
        "checks_run": checks_run,
        "pass_count": pass_count,
        "hit_count": len(hits),
        "hits": hits,
        "failure_ids": failure_ids,
    }


def _classify_json_bool_agreement(parsed: Mapping[str, Any]) -> tuple[str | None, str]:
    """Inspect boolean agreement/mismatch flags on structured checker JSON."""
    for bool_key in ("agreed", "match", "aligned"):
        if isinstance(parsed.get(bool_key), bool):
            return (
                ("agreed", "Mismatch checker confirmed alignment in structured output.")
                if parsed[bool_key]
                else ("disagreement_flagged", f"Mismatch checker returned {bool_key}=false.")
            )
    for mismatch_key in ("mismatch_detected", "has_mismatch", "disagreement"):
        if isinstance(parsed.get(mismatch_key), bool):
            return (
                ("disagreement_flagged", f"Mismatch checker returned {mismatch_key}=true.")
                if parsed[mismatch_key]
                else ("agreed", "Mismatch checker confirmed zero mismatches in structured output.")
            )
    return (None, "")


def _classify_json_status_agreement(parsed: Mapping[str, Any]) -> tuple[str | None, str]:
    """Inspect explicit verdict/status string fields on structured checker JSON."""
    for status_key in ("agreement_status", "status", "verdict"):
        raw = parsed.get(status_key)
        if isinstance(raw, str) and raw.strip():
            lowered = raw.strip().lower()
            if lowered in _DISAGREE_STATUS_VALUES:
                return ("disagreement_flagged", f"Mismatch checker verdict is {lowered!r}.")
            if lowered in _AGREE_STATUS_VALUES:
                return ("agreed", f"Mismatch checker verdict is {lowered!r}.")
    return (None, "")


def _classify_json_agreement(parsed: Mapping[str, Any]) -> tuple[str | None, str]:
    """Determine agreement status from structured checker JSON fields when present."""
    for list_key in ("mismatches", "disagreement_flags", "discrepancies", "issues"):
        items = parsed.get(list_key)
        if isinstance(items, list) and items:
            return (
                "disagreement_flagged",
                f"Mismatch checker reported {len(items)} item(s) under {list_key!r}.",
            )
    bool_status, bool_summary = _classify_json_bool_agreement(parsed)
    if bool_status is not None:
        return (bool_status, bool_summary)
    return _classify_json_status_agreement(parsed)


def _classify_structured_checker(
    parsed: Any,
    *,
    strict_audit_verdict: bool,
) -> tuple[str | None, str]:
    """Evaluate structured ``AuditVerdict`` ahead of legacy checker JSON fields."""
    verdict_status, verdict_summary = classify_audit_verdict(
        parsed,
        strict_audit_verdict=strict_audit_verdict,
    )
    if verdict_status is not None:
        return (verdict_status, verdict_summary)
    if isinstance(parsed, Mapping):
        return _classify_json_agreement(parsed)
    return (None, "")


def classify_checker_agreement(
    drafter: Mapping[str, Any],
    checker: Mapping[str, Any] | None,
    gate_summary: Mapping[str, Any],
    *,
    strict_audit_verdict: bool = False,
) -> tuple[str, str]:
    """Classify overall outcome into ``agreed``, ``disagreement_flagged``, or ``blocked``."""
    if drafter.get("status") != "ok":
        return ("blocked", "Drafter execution failed ahead of agreement evaluation.")
    if not bool(gate_summary.get("passed", False)):
        return ("blocked", "Deterministic gates blocked candidate output.")
    if not isinstance(checker, Mapping) or checker.get("status") != "ok":
        return ("blocked", "Mismatch checker execution failed ahead of agreement evaluation.")

    structured_status, structured_summary = _classify_structured_checker(
        checker.get("parsed_json"),
        strict_audit_verdict=strict_audit_verdict,
    )
    if structured_status is not None:
        return (structured_status, structured_summary)

    text = str(checker.get("output_text", "")).strip()
    residual = text
    for agreed_pat in _AGREED_PHRASE_PATTERNS:
        residual = agreed_pat.sub(" ", residual)
    for disagree_pat in _DISAGREEMENT_PATTERNS:
        if disagree_pat.search(residual):
            return (
                "disagreement_flagged",
                "Mismatch checker surfaced discrepancies requiring review.",
            )
    return (
        "agreed",
        "Drafter and mismatch checker aligned cleanly with passing deterministic gates.",
    )


def build_metrics_rollup(
    drafter: Mapping[str, Any],
    checker: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Compute combined token, cost, latency, and attempted-slot metrics."""
    checker_map = checker if isinstance(checker, Mapping) else {}
    in_tokens = _safe_non_negative_int(drafter.get("input_tokens")) + _safe_non_negative_int(
        checker_map.get("input_tokens")
    )
    out_tokens = _safe_non_negative_int(drafter.get("output_tokens")) + _safe_non_negative_int(
        checker_map.get("output_tokens")
    )
    drafter_latency = _safe_non_negative_int(drafter.get("latency_ms"))
    checker_latency = _safe_non_negative_int(checker_map.get("latency_ms"))
    estimated_cost = round(
        _safe_non_negative_float(drafter.get("estimated_cost_usd"))
        + _safe_non_negative_float(checker_map.get("estimated_cost_usd")),
        8,
    )
    attempted: list[str] = []
    for entry in (drafter, checker_map):
        mid = entry.get("model_id")
        if isinstance(mid, str) and mid.strip() and mid.strip() not in attempted:
            attempted.append(mid.strip())
    return {
        "input_tokens": in_tokens,
        "output_tokens": out_tokens,
        "total_tokens": in_tokens + out_tokens,
        "estimated_cost_usd": estimated_cost,
        "drafter_latency_ms": drafter_latency,
        "checker_latency_ms": checker_latency,
        "total_latency_ms": drafter_latency + checker_latency,
        "attempted_models": attempted,
    }
