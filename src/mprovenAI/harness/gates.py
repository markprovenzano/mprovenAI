"""Deterministic gates for the microstep harness.

Negative-framing detector, stateful-drift detector, history checks,
structural schema check, and gate-ratchet review seed.
"""

import re
from collections.abc import Mapping, Sequence
from typing import Any

NEGATIVE_TERMS = {"do not", "never", "avoid", "don't", "stop", "forbid", "prohibit"}

# Phrases that imply persistent agent memory or hard-coded model identity outside a catalog entry.
STATEFUL_DRIFT_PATTERNS = [
    r"\bI remember\b",
    r"\bwe previously decided\b",
    r"\blast time we\b",
    r"\bGrok (said|thinks|decided)\b",
    r"\bGemini (said|thinks|decided)\b",
    r"\bas Grok\b",
    r"\bas Gemini\b",
]

HISTORY_MARKERS = [
    r"conversation history",
    r"previous turns",
    r"chat log",
    r"prior messages",
]

HISTORY_PAYLOAD_KEYS = frozenset(
    {
        "conversation_history",
        "messages",
        "transcript",
        "chat_log",
        "chat_history",
        "previous_turns",
    }
)

GATE_RATCHET_DECISIONS = frozenset({"promote_to_gate", "keep_model_only"})


def negative_framing_detector(text: str) -> list[str]:
    """Return matched negative-framing terms in deterministic order. Empty list means pass.

    Uses word boundaries so substrings such as 'whenever' stay distinct from 'never'.
    """
    lower = text.lower()
    hits = []
    for term in sorted(NEGATIVE_TERMS):
        pattern = r"\b" + re.escape(term) + r"\b"
        if re.search(pattern, lower):
            hits.append(term)
    return hits


def stateful_drift_detector(text: str) -> list[str]:
    """Return matched phrases that imply persistent agent memory or hard-coded model identity.

    Empty list means pass. Model names appear only as selectable catalog entries.
    """
    hits = []
    for pattern in STATEFUL_DRIFT_PATTERNS:
        if re.search(pattern, text, re.IGNORECASE):
            hits.append(pattern)
    return hits


def conversation_history_hits(text: str) -> list[str]:
    """Return raw conversation-history markers found in text. Empty list means pass."""
    lower = text.lower()
    return [marker for marker in HISTORY_MARKERS if re.search(marker, lower)]


def projected_payload_history_hits(payload: Mapping[str, Any]) -> list[str]:
    """Return raw conversation-history keys found at the top level or ledger slice of a payload."""
    hits = sorted(key for key in payload if key in HISTORY_PAYLOAD_KEYS)
    ledger_slice = payload.get("ledger_slice")
    if isinstance(ledger_slice, Mapping):
        hits.extend(sorted(key for key in ledger_slice if key in HISTORY_PAYLOAD_KEYS))
    return hits


def structural_validator(payload: dict[str, Any], required: list[str]) -> list[str]:
    """Return missing required fields. Empty list means pass."""
    return [field for field in required if field not in payload]


def _check_shadow_rollout_guard(record: Mapping[str, Any]) -> list[str]:
    """Verify shadow-mode canary contract and thresholds ahead of blocking promotion."""
    errors: list[str] = []
    canary_suite = record.get("canary_suite")
    shadow_eval = record.get("shadow_evaluation")
    rollout_mode = str(record.get("rollout_mode") or "").strip()

    if canary_suite is not None:
        from mprovenAI.harness.gate_ratchet_canaries import (  # noqa: PLC0415
            validate_gate_ratchet_canary_contract,
        )

        errors.extend(validate_gate_ratchet_canary_contract(canary_suite))

    if shadow_eval is not None:
        if not isinstance(shadow_eval, Mapping):
            errors.append("shadow_evaluation: expected mapping")
        else:
            passed = shadow_eval.get("passed") is True
            decision = str(shadow_eval.get("promotion_decision") or "").strip()
            if not passed or decision != "promote":
                reasons = shadow_eval.get("hold_reasons") or []
                detail = "; ".join(str(item) for item in reasons) if reasons else "canary hold"
                errors.append(f"shadow_evaluation: promotion held ({detail})")
    elif rollout_mode == "blocking" and canary_suite is not None:
        errors.append(
            "shadow_evaluation: passing shadow-mode canary verification required before blocking"
        )
    return errors


def _check_promotion_fields(record: Mapping[str, Any]) -> list[str]:
    """Verify required rollout fields when a gate-ratchet decision promotes a new gate."""
    errors: list[str] = []
    target_gate = record.get("target_gate")
    if not isinstance(target_gate, str) or not target_gate.strip():
        errors.append("target_gate: required non-blank string when promoting to gate")

    scope_files = record.get("scope_files")
    if (
        not isinstance(scope_files, list)
        or not scope_files
        or any(not isinstance(item, str) or not item.strip() for item in scope_files)
    ):
        errors.append("scope_files: required non-empty list of file paths when promoting to gate")
    errors.extend(_check_shadow_rollout_guard(record))
    return errors


def _check_rationale(record: Mapping[str, Any]) -> list[str]:
    """Verify the gate-ratchet rationale is non-blank, affirmative, and stateless."""
    rationale = record.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip():
        return ["rationale: required non-blank string"]

    errors: list[str] = []
    framing_hits = negative_framing_detector(rationale)
    if framing_hits:
        errors.append(f"rationale: negative framing hits {framing_hits}")
    drift_hits = stateful_drift_detector(rationale)
    if drift_hits:
        errors.append(f"rationale: stateful drift hits {drift_hits}")
    history_hits = conversation_history_hits(rationale)
    if history_hits:
        errors.append(f"rationale: conversation history hits {history_hits}")
    return errors


def build_gate_ratchet_record(
    gap_description: str,
    decision: str,
    rationale: str,
    *,
    target_gate: str | None = None,
    scope_files: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Build a normalized gate-ratchet review record for a model-crossed gap."""
    record: dict[str, Any] = {
        "gap_description": gap_description.strip(),
        "decision": decision.strip(),
        "rationale": rationale.strip(),
    }
    if target_gate is not None:
        record["target_gate"] = target_gate.strip()
    if scope_files is not None:
        record["scope_files"] = [item.strip() for item in scope_files]
    return record


def gate_ratchet_check(record: Any) -> list[str]:
    """Validate a gate-ratchet review record for a model-crossed gap.

    Returns an empty list when valid, or deterministic error strings on violation.
    """
    if not isinstance(record, Mapping):
        return ["record: expected mapping"]

    errors: list[str] = []
    gap_description = record.get("gap_description")
    if not isinstance(gap_description, str) or not gap_description.strip():
        errors.append("gap_description: required non-blank string")

    decision = record.get("decision")
    if not isinstance(decision, str) or decision not in GATE_RATCHET_DECISIONS:
        errors.append(f"decision: expected one of {sorted(GATE_RATCHET_DECISIONS)}")

    errors.extend(_check_rationale(record))
    if decision == "promote_to_gate":
        errors.extend(_check_promotion_fields(record))

    return errors


def evaluate_gate_ratchet(record: Any) -> dict[str, Any]:
    """Evaluate a gate-ratchet review record into a structured deterministic outcome."""
    errors = gate_ratchet_check(record)
    if errors:
        return {
            "status": "blocked",
            "decision": None,
            "promote": False,
            "errors": errors,
        }

    decision = str(record["decision"])
    result: dict[str, Any] = {
        "status": "accepted",
        "decision": decision,
        "promote": decision == "promote_to_gate",
        "errors": [],
    }
    if decision == "promote_to_gate":
        result["target_gate"] = str(record["target_gate"])
        result["scope_files"] = list(record["scope_files"])
    return result
