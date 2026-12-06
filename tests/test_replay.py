"""Crash-recovery and replay tests for the Milestone 1 deterministic harness."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mprovenAI.harness.harness import load_state, run_step
from mprovenAI.harness.run_gates import check_source_files

SCHEMA_PATH = Path("catalogs/schemas/ledger.json")


class TestReplay(unittest.TestCase):
    """Verify deterministic Ledger progression and crash recovery from disk."""

    def test_walk_init_to_complete_from_disk_ledger(self) -> None:
        """Pure synchronous loop walks INIT -> INIT_COMPLETE -> COMPLETE via disk Ledger."""
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        expected_keys = set(schema["required"])

        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = Path(tmp_dir) / "current.json"

            first = run_step(ledger_path=ledger)
            self.assertEqual(first["status"], "committed")
            self.assertEqual(first["state"]["phase"], "INIT_COMPLETE")
            self.assertTrue(ledger.exists())

            disk_after_first = json.loads(ledger.read_text(encoding="utf-8"))
            self.assertEqual(set(disk_after_first.keys()), expected_keys)
            self.assertEqual(disk_after_first["phase"], "INIT_COMPLETE")
            self.assertEqual(len(disk_after_first["audit_log"]), 1)

            second = run_step(ledger_path=ledger)
            self.assertEqual(second["status"], "committed")
            self.assertEqual(second["state"]["phase"], "COMPLETE")

            disk_after_second = json.loads(ledger.read_text(encoding="utf-8"))
            self.assertEqual(set(disk_after_second.keys()), expected_keys)
            self.assertEqual(disk_after_second["phase"], "COMPLETE")
            self.assertEqual(len(disk_after_second["audit_log"]), 2)

    def test_crash_after_first_commit_resumes_from_disk(self) -> None:
        """Fresh reload after step 1 resumes from the committed Ledger on disk."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = Path(tmp_dir) / "current.json"

            first = run_step(ledger_path=ledger)
            self.assertEqual(first["status"], "committed")

            reloaded = load_state(ledger_path=ledger)
            self.assertEqual(reloaded["phase"], "INIT_COMPLETE")
            self.assertEqual(len(reloaded["audit_log"]), 1)

            resumed = run_step(ledger_path=ledger)
            self.assertEqual(resumed["status"], "committed")
            self.assertEqual(resumed["state"]["phase"], "COMPLETE")
            self.assertEqual(len(resumed["state"]["audit_log"]), 2)

    def test_crash_before_commit_preserves_last_committed_ledger(self) -> None:
        """A crash before commit keeps the previous Ledger intact for clean replay."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = Path(tmp_dir) / "current.json"

            first = run_step(ledger_path=ledger)
            self.assertEqual(first["status"], "committed")
            self.assertEqual(first["state"]["phase"], "INIT_COMPLETE")

            with (
                patch(
                    "mprovenAI.harness.harness.init_handler",
                    side_effect=RuntimeError("simulated crash"),
                ),
                self.assertRaises(RuntimeError),
            ):
                run_step(ledger_path=ledger)

            recovered = load_state(ledger_path=ledger)
            self.assertEqual(recovered["phase"], "INIT_COMPLETE")
            self.assertEqual(len(recovered["audit_log"]), 1)

            replayed = run_step(ledger_path=ledger)
            self.assertEqual(replayed["status"], "committed")
            self.assertEqual(replayed["state"]["phase"], "COMPLETE")
            self.assertEqual(len(replayed["state"]["audit_log"]), 2)

    def test_deterministic_gates_run_before_handler(self) -> None:
        """Deterministic gates block unsafe context before the handler executes."""
        with (
            tempfile.TemporaryDirectory() as tmp_dir,
            patch("mprovenAI.harness.harness.init_handler") as mock_handler,
        ):
            ledger = Path(tmp_dir) / "current.json"

            history_result = run_step(step_name="conversation history", ledger_path=ledger)
            self.assertEqual(history_result["status"], "blocked")
            mock_handler.assert_not_called()
            self.assertFalse(ledger.exists())

            framing_result = run_step(step_name="do not proceed", ledger_path=ledger)
            self.assertEqual(framing_result["status"], "blocked")
            mock_handler.assert_not_called()
            self.assertFalse(ledger.exists())

    def test_blocked_handler_output_preserves_disk_ledger(self) -> None:
        """Blocked handler deltas keep the last committed Ledger unchanged on disk."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = Path(tmp_dir) / "current.json"

            first = run_step(ledger_path=ledger)
            self.assertEqual(first["status"], "committed")

            empty_handoff = {
                "phase_delta": "COMPLETE",
                "artifacts_added": [],
                "handoff_summary": "",
            }
            with patch("mprovenAI.harness.harness.init_handler", return_value=empty_handoff):
                blocked_empty = run_step(ledger_path=ledger)
            self.assertEqual(blocked_empty["status"], "blocked")

            negative_handoff = {
                "phase_delta": "COMPLETE",
                "artifacts_added": [],
                "handoff_summary": "Do not commit this step.",
            }
            with patch("mprovenAI.harness.harness.init_handler", return_value=negative_handoff):
                blocked_framing = run_step(ledger_path=ledger)
            self.assertEqual(blocked_framing["status"], "blocked")

            after_blocks = load_state(ledger_path=ledger)
            self.assertEqual(after_blocks["phase"], "INIT_COMPLETE")
            self.assertEqual(len(after_blocks["audit_log"]), 1)

    def test_source_file_gates_use_utf8_encoding(self) -> None:
        """Source-file deterministic gates read UTF-8 cleanly."""
        self.assertFalse(check_source_files())


if __name__ == "__main__":
    unittest.main()
