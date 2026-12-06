"""Unit tests for Milestone 3 closeout gate-ratchet and step-decision helpers."""

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from mprovenAI.harness.gates import (
    build_gate_ratchet_record,
    evaluate_gate_ratchet,
    gate_ratchet_check,
)
from mprovenAI.harness.harness import load_state, run_step
from mprovenAI.harness.validate import (
    build_step_decision,
    check_step_decision_text_gates,
    evaluate_step_decision,
)


class TestGateRatchetHelpers(unittest.TestCase):
    """Verify deterministic gate-ratchet record construction and evaluation."""

    def test_build_and_evaluate_promote_to_gate_record(self) -> None:
        """Normalized promote_to_gate records evaluate as accepted promotions."""
        record = build_gate_ratchet_record(
            gap_description="  Model resolved ambiguous phase output.  ",
            decision="  promote_to_gate ",
            rationale="  Deterministic check enforces schema rules at zero token cost. ",
            target_gate="  evaluate_step_decision ",
            scope_files=(" harness/validate.py ", " tests/test_milestone3_closeout.py "),
        )
        self.assertEqual(record["gap_description"], "Model resolved ambiguous phase output.")
        self.assertEqual(record["decision"], "promote_to_gate")
        self.assertEqual(record["target_gate"], "evaluate_step_decision")
        self.assertEqual(
            record["scope_files"],
            ["harness/validate.py", "tests/test_milestone3_closeout.py"],
        )

        outcome = evaluate_gate_ratchet(record)
        self.assertEqual(
            outcome,
            {
                "status": "accepted",
                "decision": "promote_to_gate",
                "promote": True,
                "errors": [],
                "target_gate": "evaluate_step_decision",
                "scope_files": ["harness/validate.py", "tests/test_milestone3_closeout.py"],
            },
        )

    def test_build_and_evaluate_keep_model_only_record(self) -> None:
        """Normalized keep_model_only records omit promotion keys and evaluate cleanly."""
        record = build_gate_ratchet_record(
            gap_description="Model synthesized open architectural prose.",
            decision="keep_model_only",
            rationale="Open synthesis stays model-driven until a deterministic rule emerges.",
        )
        self.assertNotIn("target_gate", record)
        self.assertNotIn("scope_files", record)

        outcome = evaluate_gate_ratchet(record)
        self.assertEqual(
            outcome,
            {
                "status": "accepted",
                "decision": "keep_model_only",
                "promote": False,
                "errors": [],
            },
        )

    def test_evaluate_gate_ratchet_blocks_invalid_and_history_leaking_records(self) -> None:
        """Invalid structures, missing rollout fields, and unsafe rationales block."""
        non_mapping = evaluate_gate_ratchet(["invalid"])
        self.assertEqual(non_mapping["status"], "blocked")
        self.assertFalse(non_mapping["promote"])
        self.assertIsNone(non_mapping["decision"])
        self.assertEqual(non_mapping["errors"], ["record: expected mapping"])

        missing_rollout = build_gate_ratchet_record(
            gap_description="Repeated schema drift.",
            decision="promote_to_gate",
            rationale="Deterministic check catches the drift reliably.",
        )
        blocked_rollout = evaluate_gate_ratchet(missing_rollout)
        self.assertEqual(blocked_rollout["status"], "blocked")
        self.assertTrue(any("target_gate:" in err for err in blocked_rollout["errors"]))
        self.assertTrue(any("scope_files:" in err for err in blocked_rollout["errors"]))

        history_record = build_gate_ratchet_record(
            gap_description="Repeated formatting gap.",
            decision="keep_model_only",
            rationale="Review relied on prior conversation history text.",
        )
        history_errors = gate_ratchet_check(history_record)
        self.assertTrue(any("conversation history hits" in err for err in history_errors))
        blocked_history = evaluate_gate_ratchet(history_record)
        self.assertEqual(blocked_history["status"], "blocked")
        self.assertEqual(blocked_history["errors"], history_errors)


class TestStepDecisionHelpers(unittest.TestCase):
    """Verify canonical step-decision builders and combined schema/gate evaluation."""

    def test_build_step_decision_minimal_and_extended_shapes(self) -> None:
        """Minimal and extended built step decisions satisfy schema and output gates."""
        minimal = build_step_decision(
            phase_delta="INIT_COMPLETE",
            handoff_summary="Outcome: init microstep completed deterministically.",
        )
        self.assertEqual(
            minimal,
            {
                "phase_delta": "INIT_COMPLETE",
                "artifacts_added": [],
                "handoff_summary": "Outcome: init microstep completed deterministically.",
            },
        )
        self.assertEqual(
            evaluate_step_decision(minimal),
            {"status": "valid", "reason": None, "errors": []},
        )

        extended = build_step_decision(
            phase_delta="COMPLETE",
            handoff_summary="Outcome: milestone closeout validated.",
            artifacts_added=("harness/gates.py", "harness/validate.py"),
            decision_status="complete",
            next_step="review",
        )
        self.assertEqual(extended["artifacts_added"], ["harness/gates.py", "harness/validate.py"])
        self.assertEqual(extended["decision_status"], "complete")
        self.assertEqual(extended["next_step"], "review")
        self.assertEqual(
            evaluate_step_decision(extended),
            {"status": "valid", "reason": None, "errors": []},
        )

    def test_check_step_decision_text_gates_detects_framing_drift_and_history(self) -> None:
        """Text gate helper flags negative framing, stateful drift, and raw history."""
        clean = build_step_decision(
            phase_delta="INIT_COMPLETE",
            handoff_summary="Outcome: projected slice processed cleanly.",
            next_step="finalize",
        )
        self.assertIsNone(check_step_decision_text_gates(clean))

        framing = build_step_decision(
            phase_delta="INIT_COMPLETE",
            handoff_summary="Do not proceed further.",
        )
        self.assertIn("negative framing in output", str(check_step_decision_text_gates(framing)))

        drift = build_step_decision(
            phase_delta="INIT_COMPLETE",
            handoff_summary="Outcome: clean summary.",
            next_step="I remember earlier work",
        )
        self.assertIn("stateful drift in output", str(check_step_decision_text_gates(drift)))

        history = build_step_decision(
            phase_delta="INIT_COMPLETE",
            handoff_summary="Carried over from conversation history.",
        )
        self.assertIn(
            "conversation history in output", str(check_step_decision_text_gates(history))
        )

    def test_evaluate_step_decision_blocks_schema_and_policy_failures(self) -> None:
        """Schema violations and unsafe output text return structured blocked outcomes."""
        extra_field = {
            **build_step_decision(
                phase_delta="COMPLETE",
                handoff_summary="Outcome: clean.",
            ),
            "unexpected_key": True,
        }
        schema_outcome = evaluate_step_decision(extra_field)
        self.assertEqual(schema_outcome["status"], "blocked")
        self.assertIn("schema validation failed", str(schema_outcome["reason"]))
        self.assertTrue(schema_outcome["errors"])

        unsafe_text = build_step_decision(
            phase_delta="COMPLETE",
            handoff_summary="Never skip deterministic checks.",
        )
        text_outcome = evaluate_step_decision(unsafe_text)
        self.assertEqual(text_outcome["status"], "blocked")
        self.assertIn("negative framing in output", str(text_outcome["reason"]))
        self.assertEqual(text_outcome["errors"], [text_outcome["reason"]])

    def test_harness_commits_built_step_decision_with_zero_active_models(self) -> None:
        """Pluggable handler using build_step_decision commits cleanly through the 6-step loop."""

        def helper_handler(ledger_slice: dict[str, Any]) -> dict[str, Any]:
            phase = str(ledger_slice.get("phase", "INIT"))
            next_phase = "COMPLETE" if phase == "INIT_COMPLETE" else "INIT_COMPLETE"
            return build_step_decision(
                phase_delta=next_phase,
                handoff_summary=f"Outcome: advanced from {phase} to {next_phase}.",
                artifacts_added=("harness/validate.py",),
                decision_status="complete" if next_phase == "COMPLETE" else "proceed",
                next_step="finalize",
            )

        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = Path(tmp_dir) / "current.json"
            first = run_step(ledger_path=ledger, handler=helper_handler)
            self.assertEqual(first["status"], "committed")
            self.assertEqual(first["state"]["phase"], "INIT_COMPLETE")

            second = run_step(ledger_path=ledger, handler=helper_handler)
            self.assertEqual(second["status"], "committed")
            self.assertEqual(second["state"]["phase"], "COMPLETE")

            persisted = load_state(ledger_path=ledger)
            self.assertEqual(persisted["phase"], "COMPLETE")
            self.assertEqual(len(persisted["audit_log"]), 2)

        models_catalog = json.loads(Path("catalogs/models.json").read_text(encoding="utf-8"))
        active_models = [
            entry for entry in models_catalog["models"] if entry.get("status") == "active"
        ]
        self.assertEqual(active_models, [])
        self.assertFalse(Path("catalogs/choice.json").exists())


if __name__ == "__main__":
    unittest.main()
