"""Unit tests for Milestone 4 Step 5 dynamic harness loops and thin CI guardrails."""

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.harness import (
    HARNESSES_CATALOG_PATH,
    VALID_EXECUTION_STAGES,
    ApprovalCallback,
    build_execution_sequence,
    load_harnesses_catalog,
    load_state,
    resolve_harness_profile,
    run_loop,
    run_step,
)
from mprovenAI.harness.run_gates import load_gates_catalog, run_gates_from_catalog
from mprovenAI.harness.validate import load_schema, validate_payload


def _sample_profile(**overrides: Any) -> dict[str, Any]:
    """Construct a schema-valid harness profile dictionary with optional overrides."""
    base: dict[str, Any] = {
        "harness_id": "custom",
        "harness_type": "dev",
        "max_iterations": 5,
        "max_tool_calls_per_turn": 4,
        "environment": "local",
        "network_access": "disabled",
        "filesystem_mount": "workspace_rw",
        "stop_conditions": [
            "ledger_phase_complete",
            "deterministic_gate_blocked",
            "max_iterations_reached",
        ],
        "loop_detection_threshold": 2,
        "max_wall_clock_seconds": 60,
        "human_approval_gate": False,
        "status": "active",
    }
    base.update(overrides)
    return base


class TestDefensiveHarnessCatalogLoader(unittest.TestCase):
    """Verify harnesses.json loading and profile resolution fail closed defensively."""

    def test_load_harnesses_catalog_handles_missing_malformed_and_partial_entries(self) -> None:
        """Missing, unreadable, wrong-root, and invalid entries report diagnostics cleanly."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)

            profiles, errors = load_harnesses_catalog(root / "missing.json")
            self.assertEqual(profiles, [])
            self.assertTrue(errors)

            malformed = root / "malformed.json"
            malformed.write_text("{not json", encoding="utf-8")
            profiles, errors = load_harnesses_catalog(malformed)
            self.assertEqual(profiles, [])
            self.assertTrue(errors)

            wrong_root = root / "wrong_root.json"
            wrong_root.write_text("[]", encoding="utf-8")
            profiles, errors = load_harnesses_catalog(wrong_root)
            self.assertEqual(profiles, [])
            self.assertTrue(errors)

            missing_array = root / "missing_array.json"
            missing_array.write_text(json.dumps({"other": []}), encoding="utf-8")
            profiles, errors = load_harnesses_catalog(missing_array)
            self.assertEqual(profiles, [])
            self.assertTrue(errors)

            partial = root / "partial.json"
            partial.write_text(
                json.dumps(
                    {
                        "harnesses": [
                            "not-an-object",
                            {"harness_type": "dev"},
                            _sample_profile(harness_id="bad_iter", max_iterations=0),
                            _sample_profile(harness_id="bad_bool", human_approval_gate="yes"),
                            _sample_profile(harness_id="bad_stops", stop_conditions=[""]),
                            _sample_profile(harness_id="good_dev"),
                        ]
                    }
                ),
                encoding="utf-8",
            )
            profiles, errors = load_harnesses_catalog(partial)
            self.assertEqual([item["harness_id"] for item in profiles], ["good_dev"])
            self.assertEqual(len(errors), 5)

    def test_resolve_harness_profile_defaults_to_active_and_rejects_invalid_lookups(self) -> None:
        """Default lookup selects active dev profile and rejects absent or invalid configs."""
        profile, error = resolve_harness_profile(catalog_path=HARNESSES_CATALOG_PATH)
        self.assertIsNone(error)
        self.assertIsNotNone(profile)
        assert profile is not None
        self.assertEqual(profile["harness_id"], "dev")

        prod_profile, prod_error = resolve_harness_profile(
            "prod",
            catalog_path=HARNESSES_CATALOG_PATH,
        )
        self.assertIsNone(prod_error)
        self.assertIsNotNone(prod_profile)

        blank_profile, blank_error = resolve_harness_profile(
            "   ",
            catalog_path=HARNESSES_CATALOG_PATH,
        )
        self.assertIsNone(blank_profile)
        self.assertIn("invalid harness_id", str(blank_error))

        missing_profile, missing_error = resolve_harness_profile(
            "nonexistent",
            catalog_path=HARNESSES_CATALOG_PATH,
        )
        self.assertIsNone(missing_profile)
        self.assertIn("missing from catalog", str(missing_error))

        with tempfile.TemporaryDirectory() as tmp_dir:
            planned_only = Path(tmp_dir) / "harnesses.json"
            planned_only.write_text(
                json.dumps({"harnesses": [_sample_profile(harness_id="prod", status="planned")]}),
                encoding="utf-8",
            )
            none_active, none_error = resolve_harness_profile(catalog_path=planned_only)
            self.assertIsNone(none_active)
            self.assertIn("zero active harness profiles", str(none_error))


class TestDynamicExecutionSequence(unittest.TestCase):
    """Verify dynamic execution sequence construction and ordering invariants."""

    def test_live_profiles_declare_divergent_valid_sequences(self) -> None:
        """Dev, prod, and ci_review profiles construct distinct valid stage sequences."""
        dev_profile, _ = resolve_harness_profile("dev")
        prod_profile, _ = resolve_harness_profile("prod")
        review_profile, _ = resolve_harness_profile("ci_review")
        assert dev_profile is not None
        assert prod_profile is not None
        assert review_profile is not None

        dev_seq, dev_err = build_execution_sequence(dev_profile)
        prod_seq, prod_err = build_execution_sequence(prod_profile)
        review_seq, review_err = build_execution_sequence(review_profile)

        self.assertIsNone(dev_err)
        self.assertIsNone(prod_err)
        self.assertIsNone(review_err)
        self.assertEqual(
            dev_seq,
            (
                "load_state",
                "project_context",
                "pre_call_gates",
                "invoke_handler",
                "post_call_gates",
                "commit_state",
            ),
        )
        self.assertIn("human_approval_gate", prod_seq)
        self.assertIn("commit_state", prod_seq)
        self.assertNotIn("commit_state", review_seq)
        self.assertTrue(set(prod_seq).issubset(set(VALID_EXECUTION_STAGES)))

    def test_sequence_derivation_when_execution_stages_omitted(self) -> None:
        """Profiles omitting execution_stages derive divergent sequences from attributes."""
        dev_seq, dev_err = build_execution_sequence(_sample_profile(harness_type="dev"))
        self.assertIsNone(dev_err)
        self.assertNotIn("human_approval_gate", dev_seq)
        self.assertIn("commit_state", dev_seq)

        prod_seq, prod_err = build_execution_sequence(
            _sample_profile(
                harness_id="prod",
                harness_type="prod",
                human_approval_gate=True,
                stop_conditions=["ledger_phase_complete", "human_approval_required"],
            )
        )
        self.assertIsNone(prod_err)
        self.assertIn("human_approval_gate", prod_seq)
        self.assertIn("commit_state", prod_seq)

        review_seq, review_err = build_execution_sequence(
            _sample_profile(harness_id="review", harness_type="review")
        )
        self.assertIsNone(review_err)
        self.assertNotIn("commit_state", review_seq)

    def test_build_execution_sequence_rejects_malformed_or_unsafe_stage_orders(self) -> None:
        """Unknown stages, duplicates, empty lists, and invariant violations fail closed."""
        invalid_cases: list[tuple[str, Any]] = [
            ("empty list", []),
            ("non-list", "load_state"),
            ("unknown stage", ["load_state", "mystery_stage"]),
            ("duplicate stage", ["load_state", "load_state"]),
            (
                "handler before pre_call_gates",
                ["load_state", "project_context", "invoke_handler", "pre_call_gates"],
            ),
            (
                "commit before post_call_gates",
                [
                    "load_state",
                    "project_context",
                    "pre_call_gates",
                    "invoke_handler",
                    "commit_state",
                    "post_call_gates",
                ],
            ),
            (
                "commit before human_approval_gate",
                [
                    "load_state",
                    "project_context",
                    "pre_call_gates",
                    "invoke_handler",
                    "post_call_gates",
                    "commit_state",
                    "human_approval_gate",
                ],
            ),
        ]
        for label, raw_stages in invalid_cases:
            with self.subTest(case=label):
                seq, err = build_execution_sequence(
                    _sample_profile(),
                    loop_topology={"topology_id": "invalid_case", "execution_stages": raw_stages},
                )
                self.assertEqual(seq, ())
                self.assertIsNotNone(err)

        inline_seq, inline_err = build_execution_sequence(
            _sample_profile(execution_stages=["load_state", "project_context"])
        )
        self.assertEqual(inline_seq, ())
        self.assertIn("default_loop_topology_id", str(inline_err))


class TestDivergentHarnessLoops(unittest.TestCase):
    """Verify dev, prod, and ci_review execution and bounded loop enforcement."""

    def test_prod_profile_enforces_human_approval_gate_ahead_of_commit(self) -> None:
        """Prod profile blocks without approval or on decline, and commits when approved."""
        approval_events: list[dict[str, Any]] = []

        def approve(payload: Any) -> bool:
            approval_events.append(dict(payload))
            return True

        def decline(_payload: Any) -> bool:
            return False

        approve_cb: ApprovalCallback = approve
        decline_cb: ApprovalCallback = decline

        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = Path(tmp_dir) / "current.json"

            missing_cb = run_step(ledger_path=ledger, harness_id="prod")
            self.assertEqual(missing_cb["status"], "blocked")
            self.assertIn("human_approval_required", missing_cb["reason"])
            self.assertIn("human_approval_gate", missing_cb["stages_executed"])
            self.assertFalse(ledger.exists())

            declined = run_step(
                ledger_path=ledger,
                harness_id="prod",
                approval_callback=decline_cb,
            )
            self.assertEqual(declined["status"], "blocked")
            self.assertIn("human_approval_required", declined["reason"])
            self.assertFalse(ledger.exists())

            approved = run_step(
                ledger_path=ledger,
                harness_id="prod",
                approval_callback=approve_cb,
            )
            self.assertEqual(approved["status"], "committed")
            self.assertEqual(approved["harness_id"], "prod")
            self.assertEqual(approved["state"]["phase"], "INIT_COMPLETE")
            self.assertIn("human_approval_gate", approved["stages_executed"])
            self.assertIn("commit_state", approved["stages_executed"])
            self.assertEqual(len(approval_events), 1)
            self.assertEqual(approval_events[0]["harness_id"], "prod")
            self.assertEqual(load_state(ledger)["phase"], "INIT_COMPLETE")

    def test_ci_review_profile_validates_without_mutating_disk_ledger(self) -> None:
        """Read-only ci_review profile runs validation stages and preserves disk untouched."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = Path(tmp_dir) / "current.json"
            result = run_step(ledger_path=ledger, harness_id="ci_review")
            self.assertEqual(result["status"], "reviewed")
            self.assertEqual(result["harness_id"], "ci_review")
            self.assertNotIn("commit_state", result["stages_executed"])
            self.assertFalse(ledger.exists())

    def test_run_step_blocks_cleanly_on_missing_or_corrupt_harnesses_catalog(self) -> None:
        """Missing or malformed harnesses.json returns structured blocked results safely."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            ledger = root / "current.json"

            missing_result = run_step(
                ledger_path=ledger,
                harnesses_catalog_path=root / "absent.json",
            )
            self.assertEqual(missing_result["status"], "blocked")
            self.assertIn("harness profile failed", missing_result["reason"])

            corrupt_catalog = root / "corrupt.json"
            corrupt_catalog.write_text("{broken", encoding="utf-8")
            corrupt_result = run_step(
                ledger_path=ledger,
                harnesses_catalog_path=corrupt_catalog,
            )
            self.assertEqual(corrupt_result["status"], "blocked")
            self.assertIn("harness profile failed", corrupt_result["reason"])
            self.assertFalse(ledger.exists())

    def test_run_loop_drives_dev_prod_ci_review_and_enforces_bounds(self) -> None:
        """Bounded run_loop respects stop_conditions, loop_detection_threshold, and limits."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)

            dev_ledger = root / "dev.json"
            dev_outcome = run_loop(ledger_path=dev_ledger, harness_id="dev")
            self.assertEqual(dev_outcome["status"], "completed")
            self.assertEqual(dev_outcome["stop_reason"], "ledger_phase_complete")
            self.assertEqual(dev_outcome["iterations"], 2)
            self.assertEqual(load_state(dev_ledger)["phase"], "COMPLETE")

            prod_ledger = root / "prod.json"
            prod_blocked = run_loop(ledger_path=prod_ledger, harness_id="prod")
            self.assertEqual(prod_blocked["status"], "blocked")
            self.assertEqual(prod_blocked["stop_reason"], "human_approval_required")
            self.assertEqual(prod_blocked["iterations"], 1)
            self.assertFalse(prod_ledger.exists())

            prod_ok = run_loop(
                ledger_path=prod_ledger,
                harness_id="prod",
                approval_callback=lambda _payload: True,
            )
            self.assertEqual(prod_ok["status"], "completed")
            self.assertEqual(prod_ok["stop_reason"], "ledger_phase_complete")
            self.assertEqual(prod_ok["iterations"], 2)

            review_ledger = root / "review.json"
            review_outcome = run_loop(ledger_path=review_ledger, harness_id="ci_review")
            self.assertEqual(review_outcome["status"], "completed")
            self.assertEqual(review_outcome["stop_reason"], "review_checks_complete")
            self.assertEqual(review_outcome["iterations"], 1)
            self.assertFalse(review_ledger.exists())

            # Loop detection halts repeated identical phases at loop_detection_threshold.
            stuck_ledger = root / "stuck.json"

            def stuck_handler(_slice: dict[str, Any]) -> dict[str, Any]:
                return {
                    "phase_delta": "STUCK_PHASE",
                    "artifacts_added": [],
                    "handoff_summary": "Outcome: remained in repeating phase.",
                }

            stuck_outcome = run_loop(
                ledger_path=stuck_ledger,
                harness_id="dev",
                handler=stuck_handler,
            )
            self.assertEqual(stuck_outcome["status"], "halted")
            self.assertEqual(stuck_outcome["stop_reason"], "loop_detected")
            self.assertEqual(stuck_outcome["iterations"], 3)

            # Max iterations caps non-repeating non-complete progression cleanly.
            capped_catalog = root / "capped_harnesses.json"
            capped_catalog.write_text(
                json.dumps(
                    {
                        "harnesses": [
                            _sample_profile(
                                harness_id="capped",
                                max_iterations=2,
                                loop_detection_threshold=5,
                            )
                        ]
                    }
                ),
                encoding="utf-8",
            )
            step_counter = {"n": 0}

            def progressing_handler(_slice: dict[str, Any]) -> dict[str, Any]:
                step_counter["n"] += 1
                return {
                    "phase_delta": f"PHASE_{step_counter['n']}",
                    "artifacts_added": [],
                    "handoff_summary": f"Outcome: advanced to phase {step_counter['n']}.",
                }

            capped_outcome = run_loop(
                ledger_path=root / "capped.json",
                harness_id="capped",
                harnesses_catalog_path=capped_catalog,
                handler=progressing_handler,
            )
            self.assertEqual(capped_outcome["status"], "halted")
            self.assertEqual(capped_outcome["stop_reason"], "max_iterations_reached")
            self.assertEqual(capped_outcome["iterations"], 2)


class TestThinCIWorkflowAndCatalogGuardrails(unittest.TestCase):
    """Verify GitHub workflow stays a thin runner and CI tools live in JSON catalogs."""

    def test_github_workflow_is_thin_runner_backed_by_catalog_gates(self) -> None:
        """Workflow YAML runs catalog gates, coverage, gitleaks, and codecov cleanly."""
        workflow_path = Path(".github/workflows/gates.yml")
        workflow_text = workflow_path.read_text(encoding="utf-8")

        self.assertIn("python -m mprovenAI.harness.run_gates", workflow_text)
        self.assertIn("unittest discover -s tests -v", workflow_text)
        self.assertIn("gitleaks/gitleaks-action", workflow_text)
        self.assertIn("codecov/codecov-action", workflow_text)
        self.assertNotIn("negative-framing", workflow_text)
        self.assertNotIn("stateful-drift", workflow_text)

        gates, errors = load_gates_catalog()
        self.assertEqual(errors, [])
        guardrail = next(
            (gate for gate in gates if gate.get("check_id") == "ci_workflow_guardrail_check"),
            None,
        )
        self.assertIsNotNone(guardrail)
        assert guardrail is not None
        self.assertEqual(guardrail.get("status"), "active")

    def test_ci_tools_and_harnesses_validate_strictly_against_schemas(self) -> None:
        """Gitleaks, Codecov, and default_loop_topology_id pass strict Draft 2020-12 schemas."""
        tools_data, tools_err = load_catalog_payload(Path("catalogs/tools.json"))
        gates_data, gates_err = load_catalog_payload(Path("catalogs/gates.json"))
        self.assertIsNone(tools_err)
        self.assertIsNone(gates_err)
        assert tools_data is not None
        assert gates_data is not None
        harnesses_data = json.loads(Path("catalogs/harnesses.json").read_text(encoding="utf-8"))

        self.assertEqual(
            validate_payload(tools_data, load_schema(Path("catalogs/schemas/tools.json"))),
            [],
        )
        self.assertEqual(
            validate_payload(gates_data, load_schema(Path("catalogs/schemas/gates.json"))),
            [],
        )
        self.assertEqual(
            validate_payload(harnesses_data, load_schema(Path("catalogs/schemas/harnesses.json"))),
            [],
        )

        tool_ids = {entry["tool_id"] for entry in tools_data["tools"]}
        self.assertTrue({"gitleaks", "codecov"}.issubset(tool_ids))

        gate_ids = {entry["check_id"] for entry in gates_data["gates"]}
        self.assertTrue(
            {"ci_workflow_guardrail_check", "secret_scan", "codecov_coverage_upload"}.issubset(
                gate_ids
            )
        )

    def test_ci_workflow_guardrail_blocks_hardcoded_checks_in_yaml(self) -> None:
        """Dynamic ci_workflow_guardrail_check flags duplicated check names inside workflows."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            workflows_dir = root / ".github" / "workflows"
            workflows_dir.mkdir(parents=True)
            (workflows_dir / "gates.yml").write_text(
                "jobs:\n  negative-framing:\n    runs-on: ubuntu-latest\n",
                encoding="utf-8",
            )
            failures_path = root / "failures.json"
            failures_path.write_text(json.dumps({"failures": []}), encoding="utf-8")
            gates_path = root / "gates.json"
            gates_path.write_text(
                json.dumps(
                    {
                        "gates": [
                            {
                                "check_id": "ci_workflow_guardrail_check",
                                "gate_type": "regex_exclusion",
                                "blocking": True,
                                "target_scope": [".github/workflows/*.yml"],
                                "patterns": ["negative-framing", "gitleaks", "codecov"],
                                "status": "active",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                run_gates_from_catalog(
                    gates_path=gates_path,
                    failures_path=failures_path,
                    base_dir=root,
                ),
                1,
            )


if __name__ == "__main__":
    unittest.main()
