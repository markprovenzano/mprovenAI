"""Unit tests for Milestone 5 Slice 5.7: selectable loop topologies and crash-safe replay."""

from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    module_boundary_check,
    static_security_scan,
)
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.harness import (
    build_execution_sequence,
    load_state,
    resolve_harness_profile,
    run_loop,
    run_step,
)
from mprovenAI.harness.run_gates import check_catalog_integrity, run_gates_from_catalog
from mprovenAI.harness.runtime_policy import (
    LOOP_TOPOLOGIES_CATALOG_PATH,
    RL_TRAJECTORY_SCHEMA_PATH,
    load_loop_topologies_catalog,
    resolve_loop_topology,
)
from mprovenAI.harness.validate import load_schema, validate_payload


class TestLoopTopologiesCatalogAndDynamicSelection(unittest.TestCase):
    """Verify catalogs/loop_topologies.json schema, dynamic loop selection, and safety bounds."""

    def test_loop_topologies_catalog_validates_strictly_with_positive_framing(self) -> None:
        """Loop topologies catalog and schema pass Draft 2020-12 and framing checks."""
        schema_path = Path("catalogs/schemas/loop_topologies.json")
        schema_text = schema_path.read_text(encoding="utf-8")
        catalog_text = LOOP_TOPOLOGIES_CATALOG_PATH.read_text(encoding="utf-8")

        self.assertEqual(negative_framing_detector(schema_text), [])
        self.assertEqual(stateful_drift_detector(schema_text), [])
        self.assertEqual(negative_framing_detector(catalog_text), [])
        self.assertEqual(stateful_drift_detector(catalog_text), [])

        schema = load_schema(schema_path)
        catalog = json.loads(catalog_text)
        self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
        self.assertIs(schema["additionalProperties"], False)
        self.assertEqual(validate_payload(catalog, schema), [])
        self.assertTrue(validate_payload({**catalog, "extra": True}, schema))
        self.assertFalse(check_catalog_integrity())

        topologies, load_errors = load_loop_topologies_catalog()
        self.assertEqual(load_errors, [])
        self.assertIn("deterministic_six_step", topologies)
        self.assertIn("read_only_five_step_review", topologies)
        self.assertIn("telemetry_seven_step", topologies)
        self.assertIn("human_gated_seven_step", topologies)
        self.assertIn("adversarial_eight_step", topologies)
        self.assertIn("council_nine_step_arbitration", topologies)

    def test_harness_switches_loop_topologies_dynamically_via_profile_goal_and_arg(self) -> None:
        """Classic 6-step loop is one selectable catalog entry alongside alternative topologies."""
        traj_schema = load_schema(RL_TRAJECTORY_SCHEMA_PATH)

        # 1. Default dev profile selects deterministic_six_step and commits atomically.
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger_six = Path(tmp_dir) / "six_step.json"
            res_six = run_step(ledger_path=ledger_six, skill_names=())
            self.assertEqual(res_six["status"], "committed")
            self.assertEqual(res_six["loop_topology_id"], "deterministic_six_step")
            self.assertEqual(
                res_six["stages_executed"],
                [
                    "load_state",
                    "project_context",
                    "pre_call_gates",
                    "invoke_handler",
                    "post_call_gates",
                    "commit_state",
                ],
            )
            self.assertEqual(load_state(ledger_six)["phase"], "INIT_COMPLETE")
            self.assertEqual(
                res_six["telemetry_events"][-1]["loop_topology_id"], "deterministic_six_step"
            )
            self.assertEqual(validate_payload(res_six["telemetry_events"][-1], traj_schema), [])

        # 2. Explicit read_only_five_step_review runs review without writing the disk Ledger.
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger_ro = Path(tmp_dir) / "read_only.json"
            res_ro = run_step(
                ledger_path=ledger_ro,
                skill_names=(),
                loop_topology_id="read_only_five_step_review",
            )
            self.assertEqual(res_ro["status"], "reviewed")
            self.assertEqual(res_ro["loop_topology_id"], "read_only_five_step_review")
            self.assertFalse(ledger_ro.exists())
            self.assertNotIn("commit_state", res_ro["stages_executed"])

        # 3. Goal-context override selects adversarial_eight_step and runs adversarial_review.
        challenges: list[dict[str, Any]] = []

        def record_challenge(info: Mapping[str, Any]) -> dict[str, Any]:
            challenges.append(dict(info))
            return {"status": "passed", "challenge": "verified"}

        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger_adv = Path(tmp_dir) / "adv.json"
            res_adv = run_step(
                ledger_path=ledger_adv,
                skill_names=(),
                goal={"complexity": "standard", "loop_topology_id": "adversarial_eight_step"},
                adversarial_reviewer=record_challenge,
            )
            self.assertEqual(res_adv["status"], "committed")
            self.assertEqual(res_adv["loop_topology_id"], "adversarial_eight_step")
            self.assertIn("adversarial_review", res_adv["stages_executed"])
            self.assertIn("emit_telemetry", res_adv["stages_executed"])
            self.assertEqual(len(challenges), 1)
            self.assertEqual(
                res_adv["telemetry_events"][-1]["loop_topology_id"],
                "adversarial_eight_step",
            )

    def test_run_loop_topology_selection_fail_closed_invariants_and_crash_safety(self) -> None:
        """run_loop honors loop_topology_id, blocks unknown/unsafe topologies, preserves Ledger."""
        # 1. run_loop executes telemetry_seven_step cleanly and reports topology ID.
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger_loop = Path(tmp_dir) / "loop.json"
            loop_res = run_loop(
                ledger_path=ledger_loop,
                skill_names=(),
                loop_topology_id="telemetry_seven_step",
                handler=lambda _slice: {
                    "phase_delta": "COMPLETE",
                    "artifacts_added": [],
                    "handoff_summary": "Outcome: loop completed under telemetry_seven_step.",
                },
            )
            self.assertEqual(loop_res["status"], "completed")
            self.assertEqual(loop_res["loop_topology_id"], "telemetry_seven_step")
            self.assertIn("emit_telemetry", loop_res["execution_sequence"])

        # 2. Unknown loop_topology_id fails closed on both run_step and run_loop.
        with tempfile.TemporaryDirectory() as tmp_dir:
            bad_step = run_step(
                ledger_path=Path(tmp_dir) / "bad.json",
                skill_names=(),
                loop_topology_id="nonexistent_topology",
            )
            self.assertEqual(bad_step["status"], "blocked")
            self.assertIn("loop_topology", bad_step["reason"])
            bad_loop = run_loop(
                ledger_path=Path(tmp_dir) / "bad_loop.json",
                skill_names=(),
                loop_topology_id="nonexistent_topology",
            )
            self.assertEqual(bad_loop["status"], "blocked")
            self.assertEqual(bad_loop["stop_reason"], "invalid_execution_sequence")

        # 3. Malformed topology bypassing pre_call_gates is rejected by locked invariants.
        profile, err = resolve_harness_profile("dev")
        self.assertIsNone(err)
        assert profile is not None
        unsafe_topology = {
            "topology_id": "unsafe_skip_gates",
            "execution_stages": ["load_state", "project_context", "invoke_handler", "commit_state"],
        }
        seq, seq_err = build_execution_sequence(profile, loop_topology=unsafe_topology)
        self.assertEqual(seq, ())
        self.assertIsNotNone(seq_err)

        # 4. Crash-safety preserved across selectable topologies when handler raises RuntimeError.
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger_crash = Path(tmp_dir) / "crash.json"
            first = run_step(
                ledger_path=ledger_crash,
                skill_names=(),
                loop_topology_id="telemetry_seven_step",
            )
            self.assertEqual(first["status"], "committed")
            snapshot_before = ledger_crash.read_text(encoding="utf-8")

            def crashing(_slice: dict[str, Any]) -> dict[str, Any]:
                raise RuntimeError("simulated crash under alternate topology")

            with self.assertRaisesRegex(RuntimeError, "simulated crash"):
                run_step(
                    ledger_path=ledger_crash,
                    skill_names=(),
                    loop_topology_id="adversarial_eight_step",
                    handler=crashing,
                )
            self.assertEqual(ledger_crash.read_text(encoding="utf-8"), snapshot_before)

    def test_load_and_resolve_loop_topology_defensive_edge_cases(self) -> None:
        """Missing, corrupt, or profile-mismatched loop_topologies catalogs fail closed."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            topos, errs = load_loop_topologies_catalog(root / "missing.json")
            self.assertEqual(topos, {})
            self.assertTrue(errs)

            bad_json = root / "bad.json"
            bad_json.write_text("{not-json", encoding="utf-8")
            _, bad_errs = load_loop_topologies_catalog(bad_json)
            self.assertTrue(bad_errs)

            partial = root / "partial.json"
            partial.write_text(
                json.dumps({"loop_topologies": [{"topology_id": "no_stages"}]}),
                encoding="utf-8",
            )
            _, partial_errs = load_loop_topologies_catalog(partial)
            self.assertTrue(partial_errs)

        resolved, res_err = resolve_loop_topology(
            {"t1": {"topology_id": "t1", "execution_stages": ["load_state"], "status": "active"}},
            profile={"default_loop_topology_id": "missing_default"},
        )
        self.assertIsNone(resolved)
        self.assertIsNotNone(res_err)


class TestTopologyBoundaryAndActiveGates(unittest.TestCase):
    """Verify projection purity, adapter isolation, and active gate execution."""

    def test_purity_boundaries_complexity_and_full_gates_remain_clean(self) -> None:
        """Projection purity, adapter isolation, complexity cap, and active gates stay green."""
        self.assertEqual(module_boundary_check(Path(".")), [])
        scoped_py = [
            Path("src/mprovenAI/harness/harness.py"),
            *sorted(Path("src/mprovenAI/harness/loop").glob("*.py")),
        ]
        self.assertEqual(complexity_cap_check(scoped_py, max_complexity=10), [])
        self.assertEqual(static_security_scan(scoped_py), [])
        self.assertFalse(check_catalog_integrity())
        self.assertFalse(
            run_gates_from_catalog(
                only_check_ids=(
                    "harness_topology_parity_check",
                    "catalog_integrity_check",
                    "module_boundary_check",
                )
            )
        )


if __name__ == "__main__":
    unittest.main()
