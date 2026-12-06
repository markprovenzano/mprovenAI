"""Unit tests for Milestone 3 Slice 3B pluggable single-step handler wiring."""

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mprovenAI.harness.harness import StepHandler, load_state, run_step


class TestPluggableStepHandler(unittest.TestCase):
    """Verify injectable step-4 handlers preserve default behavior and active gates."""

    def test_default_handler_falls_back_to_init_handler(self) -> None:
        """Omitting handler invokes init_handler and commits INIT -> INIT_COMPLETE."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = Path(tmp_dir) / "current.json"
            result = run_step(ledger_path=ledger)

            self.assertEqual(result["status"], "committed")
            self.assertEqual(result["state"]["phase"], "INIT_COMPLETE")
            self.assertEqual(result["skills"], ["init-microstep"])

            persisted = load_state(ledger_path=ledger)
            self.assertEqual(persisted["phase"], "INIT_COMPLETE")
            self.assertEqual(len(persisted["audit_log"]), 1)

    def test_injected_handler_receives_projected_slice_only_and_commits(self) -> None:
        """Custom handler runs instead of init_handler on a pure projected slice."""
        received_slices: list[dict[str, Any]] = []

        def custom_handler(ledger_slice: dict[str, Any]) -> dict[str, Any]:
            received_slices.append(dict(ledger_slice))
            ledger_slice["mutated_inside_handler"] = True
            return {
                "phase_delta": "PLAN_READY",
                "artifacts_added": ["harness/harness.py"],
                "handoff_summary": "Outcome: custom handler completed init microstep cleanly.",
                "decision_status": "proceed",
                "next_step": "plan",
            }

        source_state: dict[str, Any] = {
            "phase": "INIT",
            "open_questions": ["Confirm next step"],
            "artifacts": ["skills/init-microstep.md"],
            "attempt_counts": {"init": 1},
            "audit_log": [{"phase_delta": "INIT", "handoff_summary": "seed"}],
        }

        with (
            tempfile.TemporaryDirectory() as tmp_dir,
            patch("mprovenAI.harness.harness.init_handler") as default_mock,
        ):
            ledger = Path(tmp_dir) / "current.json"
            result = run_step(
                state=source_state,
                ledger_path=ledger,
                handler=custom_handler,
            )

            default_mock.assert_not_called()
            self.assertEqual(result["status"], "committed")
            self.assertEqual(received_slices, [{"phase": "INIT"}])
            self.assertNotIn("mutated_inside_handler", source_state)
            self.assertEqual(source_state["phase"], "INIT")

            persisted = load_state(ledger_path=ledger)
            self.assertEqual(persisted["phase"], "PLAN_READY")
            self.assertEqual(
                persisted["artifacts"],
                ["skills/init-microstep.md", "harness/harness.py"],
            )
            self.assertEqual(len(persisted["audit_log"]), 2)
            self.assertEqual(persisted["audit_log"][-1]["next_step"], "plan")

    def test_injected_handler_supports_multi_step_disk_replay_and_crash_safety(self) -> None:
        """Injected handler walks phases via disk Ledger and recovers after a crash."""
        transitions: dict[str, tuple[str, str]] = {
            "INIT": ("REVIEW", "Outcome: moved to review phase."),
            "REVIEW": ("COMPLETE", "Outcome: completed review phase."),
        }

        def phase_handler(ledger_slice: dict[str, Any]) -> dict[str, Any]:
            phase = str(ledger_slice.get("phase", "INIT"))
            next_phase, summary = transitions[phase]
            return {
                "phase_delta": next_phase,
                "artifacts_added": [],
                "handoff_summary": summary,
            }

        def crashing_handler(_ledger_slice: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("simulated injected handler failure")

        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = Path(tmp_dir) / "current.json"

            first = run_step(ledger_path=ledger, handler=phase_handler)
            self.assertEqual(first["status"], "committed")
            self.assertEqual(first["state"]["phase"], "REVIEW")

            with self.assertRaises(RuntimeError):
                run_step(ledger_path=ledger, handler=crashing_handler)

            recovered = load_state(ledger_path=ledger)
            self.assertEqual(recovered["phase"], "REVIEW")
            self.assertEqual(len(recovered["audit_log"]), 1)

            second = run_step(ledger_path=ledger, handler=phase_handler)
            self.assertEqual(second["status"], "committed")
            self.assertEqual(second["state"]["phase"], "COMPLETE")
            self.assertEqual(len(second["state"]["audit_log"]), 2)

    def test_step3_pre_call_gates_block_before_injected_handler_executes(self) -> None:
        """Pre-call framing, history, and drift gates block ahead of step 4."""
        invocations: list[dict[str, Any]] = []

        def tracked_handler(ledger_slice: dict[str, Any]) -> dict[str, Any]:
            invocations.append(ledger_slice)
            return {
                "phase_delta": "COMPLETE",
                "artifacts_added": [],
                "handoff_summary": "Outcome: completed.",
            }

        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = Path(tmp_dir) / "current.json"

            history_blocked = run_step(
                step_name="conversation history",
                ledger_path=ledger,
                handler=tracked_handler,
            )
            self.assertEqual(history_blocked["status"], "blocked")
            self.assertIn("conversation history in context", history_blocked["reason"])

            framing_blocked = run_step(
                step_name="do not advance",
                ledger_path=ledger,
                handler=tracked_handler,
            )
            self.assertEqual(framing_blocked["status"], "blocked")
            self.assertIn("negative framing in context", framing_blocked["reason"])

            drift_blocked = run_step(
                ledger_path=ledger,
                skill_names=("custom-skill",),
                skill_loader=lambda _name: "I remember earlier runs.",
                handler=tracked_handler,
            )
            self.assertEqual(drift_blocked["status"], "blocked")
            self.assertIn("stateful drift in context", drift_blocked["reason"])

            self.assertEqual(invocations, [])
            self.assertFalse(ledger.exists())

    def test_step5_validation_and_gates_block_unsafe_injected_handler_deltas(self) -> None:
        """Step 5 schema and policy gates reject unsafe injected outputs without committing."""
        blocked_cases: list[tuple[str, StepHandler, str]] = [
            (
                "non-dict output",
                lambda _slice: ["invalid-root"],
                "schema validation failed",
            ),
            (
                "unexpected extra key",
                lambda _slice: {
                    "phase_delta": "COMPLETE",
                    "artifacts_added": [],
                    "handoff_summary": "Outcome: completed.",
                    "extra_key": "rejected",
                },
                "schema validation failed",
            ),
            (
                "blank artifact item",
                lambda _slice: {
                    "phase_delta": "COMPLETE",
                    "artifacts_added": ["   "],
                    "handoff_summary": "Outcome: completed.",
                },
                "schema validation failed",
            ),
            (
                "negative framing in handoff_summary",
                lambda _slice: {
                    "phase_delta": "COMPLETE",
                    "artifacts_added": [],
                    "handoff_summary": "Do not proceed past this point.",
                },
                "negative framing in output",
            ),
            (
                "stateful drift in next_step",
                lambda _slice: {
                    "phase_delta": "COMPLETE",
                    "artifacts_added": [],
                    "handoff_summary": "Outcome: completed.",
                    "next_step": "I remember next step",
                },
                "stateful drift in output",
            ),
            (
                "conversation history in handoff_summary",
                lambda _slice: {
                    "phase_delta": "COMPLETE",
                    "artifacts_added": [],
                    "handoff_summary": "Summary referencing conversation history directly.",
                },
                "conversation history in output",
            ),
        ]

        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = Path(tmp_dir) / "current.json"
            seed = run_step(ledger_path=ledger)
            self.assertEqual(seed["status"], "committed")

            for label, bad_handler, expected_reason in blocked_cases:
                with self.subTest(case=label):
                    result = run_step(ledger_path=ledger, handler=bad_handler)
                    self.assertEqual(result["status"], "blocked")
                    self.assertIn(expected_reason, result["reason"])

            persisted = load_state(ledger_path=ledger)
            self.assertEqual(persisted["phase"], "INIT_COMPLETE")
            self.assertEqual(len(persisted["audit_log"]), 1)


if __name__ == "__main__":
    unittest.main()
