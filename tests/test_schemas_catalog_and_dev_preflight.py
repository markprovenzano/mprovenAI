"""Unit tests for Milestone 5 Slice 5.2 schemas, catalog refinements, and dev preflight."""

import io
import json
import os
import sys
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import dev_preflight_check
from mprovenAI.harness.gates import (
    build_gate_ratchet_record,
    negative_framing_detector,
    stateful_drift_detector,
)
from mprovenAI.harness.run_gates import check_catalog_integrity, run_gates_from_catalog
from mprovenAI.harness.validate import (
    LEDGER_SCHEMA_PATH,
    STEP_DECISION_SCHEMA_PATH,
    load_schema,
    validate_payload,
)

SCHEMAS_DIR = Path("catalogs/schemas")


class TestSlice52NewSchemasAndMeta(unittest.TestCase):
    """Verify meta schema_maturity and the four new provisional Draft 2020-12 schemas."""

    def test_meta_catalog_declares_valid_schema_maturity_levels(self) -> None:
        """catalogs/meta.json declares schema_maturity and rejects unknown maturity labels."""
        meta_schema = load_schema(SCHEMAS_DIR / "meta.json")
        meta_data = json.loads(Path("catalogs/meta.json").read_text(encoding="utf-8"))
        self.assertEqual(validate_payload(meta_data, meta_schema), [])
        self.assertEqual(meta_data["schema_maturity"], "stable")
        self.assertEqual(meta_data["maturity_levels"], ["stable", "provisional"])
        self.assertTrue(validate_payload({**meta_data, "schema_maturity": "legacy"}, meta_schema))

    def test_four_new_provisional_schemas_enforce_strict_draft_2020_12_bounds(self) -> None:
        """goal_context, usage_snapshot, roadblock_record, and gate_ratchet_record validate."""
        schema_names = (
            "goal_context.json",
            "usage_snapshot.json",
            "roadblock_record.json",
            "gate_ratchet_record.json",
        )
        for name in schema_names:
            path = SCHEMAS_DIR / name
            text = path.read_text(encoding="utf-8")
            self.assertEqual(negative_framing_detector(text), [], name)
            self.assertEqual(stateful_drift_detector(text), [], name)
            schema = load_schema(path)
            self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
            self.assertIs(schema["additionalProperties"], False)

        goal_schema = load_schema(SCHEMAS_DIR / "goal_context.json")
        valid_goal: dict[str, Any] = {
            "goal_id": "goal-5-2",
            "complexity": "high_stakes",
            "task_priority": "high",
            "read_only": False,
            "required_capabilities": ["code_generation", "json_schema_strict"],
            "data_privacy_tier": "local_only",
            "context_tier_hint": "medium",
            "max_cost_usd": 1.5,
            "max_latency_ms": 5000,
            "mutation_triggers": ["schema_change"],
            "schema_maturity": "provisional",
        }
        self.assertEqual(validate_payload({"complexity": "standard"}, goal_schema), [])
        self.assertEqual(validate_payload(valid_goal, goal_schema), [])
        self.assertTrue(validate_payload({**valid_goal, "task_priority": "urgent"}, goal_schema))
        self.assertTrue(validate_payload({**valid_goal, "extra_field": 1}, goal_schema))

        usage_schema = load_schema(SCHEMAS_DIR / "usage_snapshot.json")
        valid_usage: dict[str, Any] = {
            "snapshot_at_utc": "2026-12-06T15:50:00Z",
            "scope": "workspace",
            "remaining_budget_usd": 42.5,
            "period_budget_usd": 50.0,
            "quota_headroom_ratio": 0.85,
            "models": [
                {
                    "model_id": "local_gpu_default",
                    "remaining_rpm": None,
                    "remaining_tpm": None,
                    "remaining_daily_tokens": None,
                    "cooldown_until_utc": None,
                    "health_status": "healthy",
                }
            ],
            "schema_maturity": "provisional",
        }
        self.assertEqual(validate_payload(valid_usage, usage_schema), [])
        self.assertTrue(
            validate_payload({**valid_usage, "quota_headroom_ratio": 1.2}, usage_schema)
        )
        self.assertTrue(
            validate_payload(
                {**valid_usage, "models": [{"model_id": "x", "health_status": "offline"}]},
                usage_schema,
            )
        )

        roadblock_schema = load_schema(SCHEMAS_DIR / "roadblock_record.json")
        valid_roadblock: dict[str, Any] = {
            "roadblock_id": "rb-001",
            "captured_at_utc": "2026-12-06T15:50:00Z",
            "source": "post_call_gate",
            "harness_id": "dev",
            "step_name": "init",
            "stage": "post_call_gates",
            "gate_id": "structural_validator",
            "failure_id": "schema_extra_field",
            "disagreement_summary": "Candidate delta emitted an undeclared field.",
            "payload_fingerprint": "sha256:abc123",
            "occurrence_count": 2,
            "ratchet_status": "captured",
            "schema_maturity": "provisional",
        }
        self.assertEqual(validate_payload(valid_roadblock, roadblock_schema), [])
        self.assertTrue(
            validate_payload({**valid_roadblock, "occurrence_count": 0}, roadblock_schema)
        )
        self.assertTrue(validate_payload({**valid_roadblock, "extra": True}, roadblock_schema))

        ratchet_schema = load_schema(SCHEMAS_DIR / "gate_ratchet_record.json")
        valid_ratchet = {
            **build_gate_ratchet_record(
                gap_description="Model caught missing schema reference in output catalog.",
                decision="promote_to_gate",
                rationale="Deterministic check enforces catalog references at zero token cost.",
                target_gate="catalog_integrity_check",
                scope_files=["catalogs/output_formats.json"],
            ),
            "roadblock_id": "rb-001",
            "recurrence_count": 2,
            "proposed_gate_type": "python_check",
            "proposed_execution_phase": "pre_commit",
            "proposed_failure_id": "schema_extra_field",
            "rollout_verified": True,
            "schema_maturity": "provisional",
        }
        self.assertEqual(validate_payload(valid_ratchet, ratchet_schema), [])
        self.assertTrue(validate_payload({**valid_ratchet, "decision": "skip"}, ratchet_schema))


class TestSlice52ExtendedCatalogsAndApprovalPolicy(unittest.TestCase):
    """Verify extended catalogs, catalog-driven approval_policy, and strict model schemas."""

    def test_all_live_catalogs_validate_and_declare_extended_model_fields(self) -> None:
        """All catalogs pass strict Draft 2020-12 validation with extended model metadata."""
        self.assertFalse(check_catalog_integrity())

        models_data, _err = load_catalog_payload(Path("catalogs/models.json"))
        assert models_data is not None
        for model in models_data["models"]:
            self.assertTrue(model.get("capabilities"), model["model_id"])
            self.assertIn("quota_policy", model)
            self.assertIn("eval_priors", model)
            self.assertIn("allowed_harness_types", model)

        routers_data = json.loads(Path("catalogs/routers.json").read_text(encoding="utf-8"))
        default_router = next(
            entry
            for entry in routers_data["routers"]
            if entry["router_id"] == "deterministic_rule_router"
        )
        self.assertTrue(default_router["selection_rules"])
        self.assertIn("scoring_weights", default_router)
        self.assertIn("quota_degradation_policy", default_router)
        self.assertIs(default_router["rl_policy"]["shadow_mode"], True)

    def test_harnesses_declare_catalog_driven_approval_policy_and_boundaries(self) -> None:
        """Harness profiles encode approval_policy modes and triggers cleanly in catalog data."""
        harnesses_data = json.loads(Path("catalogs/harnesses.json").read_text(encoding="utf-8"))
        by_id = {entry["harness_id"]: entry for entry in harnesses_data["harnesses"]}

        expected_modes = {
            "dev": ("on_mutation", True),
            "prod": ("always", False),
            "ci_review": ("on_high_stakes", False),
            "crawling_review": ("on_mutation", False),
            "council_review": ("always", False),
        }
        for harness_id, (mode, mutation_allowed) in expected_modes.items():
            profile = by_id[harness_id]
            policy = profile["approval_policy"]
            self.assertEqual(policy["mode"], mode, harness_id)
            self.assertTrue(policy["trigger_conditions"], harness_id)
            self.assertIn(policy["approver_role"], {"developer", "end_user", "code_owner"})
            self.assertIs(profile["system_mutation_allowed"], mutation_allowed, harness_id)
            self.assertIn("allow_iteration_scaling", profile["adaptive_loop_policy"])

    def test_ledger_and_step_decision_schemas_accept_provisional_roadblock_and_usage_fields(
        self,
    ) -> None:
        """ledger.json and step_decision.json validate extended provisional fields strictly."""
        ledger_schema = load_schema(LEDGER_SCHEMA_PATH)
        extended_ledger: dict[str, Any] = {
            "phase": "INIT_COMPLETE",
            "open_questions": [],
            "artifacts": ["catalogs/roadmap.json"],
            "attempt_counts": {"init": 1},
            "audit_log": [],
            "roadblocks": [
                {
                    "roadblock_id": "rb-001",
                    "stage": "post_call_gates",
                    "gate_id": "structural_validator",
                    "failure_id": "schema_extra_field",
                    "summary": "Captured extra field on candidate delta.",
                    "ratchet_status": "captured",
                }
            ],
            "roadblocks_log_ref": None,
            "usage_totals": {
                "total_input_tokens": 512,
                "total_output_tokens": 128,
                "total_cost_usd": 0.0,
                "step_count": 1,
            },
        }
        self.assertEqual(validate_payload(extended_ledger, ledger_schema), [])
        self.assertTrue(validate_payload({**extended_ledger, "unexpected": True}, ledger_schema))

        step_schema = load_schema(STEP_DECISION_SCHEMA_PATH)
        extended_decision: dict[str, Any] = {
            "phase_delta": "COMPLETE",
            "artifacts_added": ["catalogs/roadmap.json"],
            "handoff_summary": "Outcome: Slice 5.2 schemas validated.",
            "decision_status": "proceed",
            "next_step": "verify",
            "open_questions_added": ["Confirm roadblock log compaction cadence."],
            "open_questions_resolved": [],
            "disagreement_flags": [
                {
                    "source": "adversarial_review",
                    "summary": "Verify quota degradation fallback on empty local pool.",
                    "severity": "medium",
                    "requires_ratchet": False,
                }
            ],
            "ratchet_candidate": None,
        }
        self.assertEqual(validate_payload(extended_decision, step_schema), [])
        self.assertTrue(
            validate_payload({**extended_decision, "extra_key": "rejected"}, step_schema)
        )


class TestSlice52DevPreflightCheck(unittest.TestCase):
    """Verify non-blocking dev_preflight_check local checks and CI-safe behavior."""

    def test_dev_preflight_passes_for_windows_and_posix_venv_layouts(self) -> None:
        """Clean Windows and POSIX .venv layouts with required env vars return zero findings."""
        clean_env = {"PYTHONUTF8": "1", "PYTHONPATH": "src"}

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            scripts = root / ".venv" / "Scripts"
            scripts.mkdir(parents=True)
            py_exe = scripts / "python.exe"
            pc_exe = scripts / "pre-commit.exe"
            py_exe.write_text("", encoding="utf-8")
            pc_exe.write_text("", encoding="utf-8")
            self.assertEqual(
                dev_preflight_check(
                    root,
                    env=clean_env,
                    executable=str(py_exe),
                    which_fn=lambda _name: None,
                ),
                [],
            )

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            bin_dir = root / ".venv" / "bin"
            bin_dir.mkdir(parents=True)
            py_bin = bin_dir / "python"
            pc_bin = bin_dir / "pre-commit"
            py_bin.write_text("", encoding="utf-8")
            pc_bin.write_text("", encoding="utf-8")
            self.assertEqual(
                dev_preflight_check(
                    root,
                    env=clean_env,
                    executable=str(py_bin),
                    which_fn=lambda _name: None,
                ),
                [],
            )

    def test_dev_preflight_reports_actionable_guidance_and_stays_non_blocking_in_ci(self) -> None:
        """Missing .venv, interpreter mismatch, or missing env vars warn cleanly without failing."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            findings = dev_preflight_check(
                root,
                env={},
                executable="/usr/bin/python3",
                which_fn=lambda _name: None,
            )
            self.assertTrue(any(".venv missing" in item for item in findings))
            self.assertTrue(any("pre-commit" in item for item in findings))
            self.assertTrue(any("PYTHONUTF8=1" in item for item in findings))
            self.assertTrue(any("PYTHONPATH" in item for item in findings))

            # Non-blocking catalog gate returns exit 0 in a non-.venv CI workspace.
            failures_path = root / "failures.json"
            failures_path.write_text(json.dumps({"failures": []}), encoding="utf-8")
            gates_path = root / "gates.json"
            gates_path.write_text(
                json.dumps(
                    {
                        "gates": [
                            {
                                "check_id": "dev_preflight_check",
                                "gate_type": "python_check",
                                "blocking": False,
                                "target_scope": [],
                                "command_template": "python -m mprovenAI.harness.run_gates",
                                "on_fail_action": "report_warning",
                                "max_gate_retries": 0,
                                "status": "active",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with (
                unittest.mock.patch.dict(os.environ, {}, clear=True),
                unittest.mock.patch.object(sys, "executable", "/usr/bin/python3"),
                unittest.mock.patch.object(sys, "prefix", sys.base_prefix),
                redirect_stdout(io.StringIO()) as buf,
            ):
                rc = run_gates_from_catalog(
                    gates_path=gates_path,
                    failures_path=failures_path,
                    base_dir=root,
                )
            self.assertEqual(rc, 0)
            self.assertIn("ADVISORY dev_preflight_check", buf.getvalue())
            self.assertIn("WARN dev_preflight_check: non-blocking gate hit", buf.getvalue())

            # Interpreter outside existing .venv is flagged with remediation path.
            scripts = root / ".venv" / "Scripts"
            scripts.mkdir(parents=True)
            (scripts / "python.exe").write_text("", encoding="utf-8")
            (scripts / "pre-commit.exe").write_text("", encoding="utf-8")
            outside = dev_preflight_check(
                root,
                env={"PYTHONUTF8": "1", "PYTHONPATH": "src"},
                executable="C:/Python313/python.exe",
                which_fn=lambda _name: None,
            )
            self.assertTrue(any("outside .venv" in item for item in outside))


if __name__ == "__main__":
    unittest.main()
