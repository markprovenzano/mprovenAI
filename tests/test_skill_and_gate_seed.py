"""Unit tests for Milestone 3 Slice 3A skill wiring and deterministic gate tightening."""

import ast
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mprovenAI.harness.gates import (
    gate_ratchet_check,
    negative_framing_detector,
    projected_payload_history_hits,
)
from mprovenAI.harness.harness import load_state, run_step
from mprovenAI.harness.run_gates import (
    check_catalog_integrity,
    check_real_handoff_file,
    check_skill_contracts,
    gate_ratchet_review_check,
)
from mprovenAI.harness.skills import (
    SKILLS_CATALOG_PATH,
    core_skill_names,
    load_skill_summary,
    resolve_skill_path,
    resolve_step_skills,
    validate_skill_contract,
    validate_skill_contract_file,
)
from mprovenAI.harness.validate import (
    validate_ledger_state,
    validate_payload,
    validate_step_decision,
)
from mprovenAI.projection import project_ledger_slice


class TestSkillContracts(unittest.TestCase):
    """Verify deterministic loading and validation of living skill contracts."""

    def test_first_step_skill_and_core_skills_validate_and_load(self) -> None:
        """Init step skill and all seven core skills pass contract validation via skills.json."""
        core_names = core_skill_names(SKILLS_CATALOG_PATH)
        self.assertEqual(len(core_names), 7)
        self.assertEqual(resolve_step_skills("init", SKILLS_CATALOG_PATH), ("init-microstep",))

        step_path = resolve_skill_path("init-microstep", SKILLS_CATALOG_PATH)
        self.assertEqual(
            validate_skill_contract_file(
                step_path,
                require_step_metadata=True,
                catalog_path=SKILLS_CATALOG_PATH,
            ),
            [],
        )

        summary = load_skill_summary("init-microstep", SKILLS_CATALOG_PATH)
        self.assertIn("init-microstep (v1.0.0):", summary)
        self.assertIn("Exit:", summary)

        for core_name in core_names:
            core_summary = load_skill_summary(core_name, SKILLS_CATALOG_PATH)
            self.assertTrue(core_summary.startswith(f"{core_name}:"))

    def test_validate_skill_contract_flags_structural_and_policy_violations(self) -> None:
        """Missing sections, missing metadata, framing, drift, and history fail cleanly."""
        missing_sections = "# Skill: Incomplete\n\n## Purpose\nOnly purpose text.\n"
        self.assertTrue(validate_skill_contract(missing_sections))

        unsafe_skill = (
            "# Skill: Unsafe\n\n"
            "- Skill ID: unsafe-step\n"
            "- Version: 1.0.0\n"
            "- Step: init\n"
            "- Output Schema: catalogs/schemas/step_decision.json\n"
            "- Inherited Core Skills: compact-handoff\n\n"
            "## Purpose\n"
            "Do not bypass checks. I remember prior conversation history.\n\n"
            "## Context Projection Requirements\n"
            "- Read phase.\n\n"
            "## Exit Condition\n"
            "Return decision.\n"
        )
        errors = validate_skill_contract(
            unsafe_skill,
            require_step_metadata=True,
            expected_core_skills=("compact-handoff", "positive-framing"),
        )
        joined = " | ".join(errors)
        self.assertIn("missing inherited core skill: positive-framing", joined)
        self.assertIn("negative framing in skill", joined)
        self.assertIn("stateful drift in skill", joined)
        self.assertIn("conversation history in skill", joined)

    def test_resolve_skill_path_blocks_invalid_identifiers_and_missing_files(self) -> None:
        """Skill resolution rejects path traversal and absent skill files."""
        with self.assertRaises(ValueError):
            resolve_skill_path("../PLAN", SKILLS_CATALOG_PATH)
        with self.assertRaises(ValueError):
            resolve_skill_path("core/positive-framing", SKILLS_CATALOG_PATH)
        with self.assertRaises(FileNotFoundError):
            resolve_skill_path("nonexistent-skill", SKILLS_CATALOG_PATH)

    def test_validate_skill_contract_file_flags_missing_output_schema(self) -> None:
        """Step skills referencing an absent output schema file fail validation."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            tmp_catalog = tmp_root / "skills.json"
            bad_skill = tmp_root / "custom-step.md"
            tmp_catalog.write_text(
                json.dumps(
                    {
                        "skills": [
                            {
                                "skill_id": "custom-step",
                                "description": "Custom step skill.",
                                "file_path": str(bad_skill),
                                "is_core": False,
                                "steps": ["custom"],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            bad_skill.write_text(
                "# Skill: Custom Step\n\n"
                "- Skill ID: `custom-step`\n"
                "- Version: `1.0.0`\n"
                "- Step: `custom`\n"
                "- Output Schema: `catalogs/schemas/missing_schema.json`\n"
                "- Inherited Core Skills: `compact-handoff`\n\n"
                "## Purpose\nRun custom microstep.\n\n"
                "## Context Projection Requirements\n- Read projected slice.\n\n"
                "## Exit Condition\nEmit valid delta.\n",
                encoding="utf-8",
            )
            errors = validate_skill_contract_file(
                bad_skill,
                require_step_metadata=True,
                catalog_path=tmp_catalog,
            )
            self.assertTrue(any("output schema missing" in err for err in errors))


class TestSkillWiringAndLayerBoundaries(unittest.TestCase):
    """Verify first skill projection wiring and strict projection layer purity."""

    def test_run_step_wires_init_skill_into_projection_and_commits(self) -> None:
        """Default init microstep loads init-microstep skill through projection."""
        captured_prompts: list[str] = []

        def capture_prompt(projected: dict[str, Any]) -> str:
            prompt = f"Step: {projected['step']}. Skills: {projected.get('skills', [])}"
            captured_prompts.append(prompt)
            return prompt

        with (
            tempfile.TemporaryDirectory() as tmp_dir,
            patch("mprovenAI.harness.harness.render_projected_prompt", side_effect=capture_prompt),
        ):
            ledger = Path(tmp_dir) / "current.json"
            result = run_step(ledger_path=ledger)

        self.assertEqual(result["status"], "committed")
        self.assertEqual(result["skills"], ["init-microstep"])
        self.assertEqual(len(captured_prompts), 1)
        self.assertIn("init-microstep (v1.0.0):", captured_prompts[0])

    def test_projection_deduplicates_skill_names_preserving_order(self) -> None:
        """Duplicate or blank skill names normalize deterministically in projection."""
        projected = project_ledger_slice(
            {"phase": "INIT"},
            "init",
            skill_names=("init-microstep", " ", "positive-framing", "init-microstep"),
        )
        self.assertEqual(projected["skills"], ["init-microstep", "positive-framing"])

    def test_invalid_or_unsafe_skill_blocks_before_handler(self) -> None:
        """Missing, malformed, or unsafe skill text blocks ahead of step 4."""
        with (
            tempfile.TemporaryDirectory() as tmp_dir,
            patch("mprovenAI.harness.harness.init_handler") as mock_handler,
        ):
            ledger = Path(tmp_dir) / "current.json"

            missing = run_step(ledger_path=ledger, skill_names=("missing-skill",))
            self.assertEqual(missing["status"], "blocked")
            self.assertIn("skill contract failed", missing["reason"])

            bad_id = run_step(ledger_path=ledger, skill_names=("../PLAN",))
            self.assertEqual(bad_id["status"], "blocked")
            self.assertIn("skill contract failed", bad_id["reason"])

            drift_skill = run_step(
                ledger_path=ledger,
                skill_names=("custom-skill",),
                skill_loader=lambda _name: "I remember the prior session.",
            )
            self.assertEqual(drift_skill["status"], "blocked")
            self.assertIn("stateful drift in context", drift_skill["reason"])

            mock_handler.assert_not_called()
            self.assertFalse(ledger.exists())

    def test_projection_package_keeps_zero_harness_or_skills_imports(self) -> None:
        """Projection layer stays pure with zero direct imports from harness or skills."""
        forbidden_roots = {"harness", "skills", "adapters"}
        for path in sorted(Path("src/mprovenAI/projection").glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    roots = {alias.name.split(".")[0] for alias in node.names}
                    self.assertTrue(roots.isdisjoint(forbidden_roots))
                    for alias in node.names:
                        self.assertFalse(alias.name.startswith("mprovenAI.harness"))
                elif isinstance(node, ast.ImportFrom) and node.module:
                    root = node.module.split(".")[0]
                    self.assertNotIn(root, forbidden_roots)
                    self.assertFalse(node.module.startswith("mprovenAI.harness"))


class TestTightenedValidationAndGates(unittest.TestCase):
    """Verify tightened schema validation, Ledger validation, and runtime gates."""

    def test_validate_step_decision_rejects_blank_artifact_entries(self) -> None:
        """Whitespace-only strings inside artifacts_added fail validation."""
        errors = validate_step_decision(
            {
                "phase_delta": "INIT_COMPLETE",
                "artifacts_added": ["   "],
                "handoff_summary": "Outcome: init complete.",
            }
        )
        self.assertTrue(any("artifacts_added[0]: blank whitespace text" in err for err in errors))

    def test_validate_payload_supports_nested_object_constraints(self) -> None:
        """Nested object schemas validate required keys and additionalProperties."""
        schema: dict[str, Any] = {
            "type": "object",
            "required": ["meta"],
            "properties": {
                "meta": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["id"],
                    "properties": {"id": {"type": "string", "minLength": 1}},
                }
            },
        }
        self.assertEqual(validate_payload({"meta": {"id": "ok"}}, schema), [])
        self.assertTrue(validate_payload({"meta": {"id": "ok", "extra": 1}}, schema))

    def test_validate_ledger_state_checks_schema_and_attempt_counts(self) -> None:
        """Ledger validator accepts valid state and rejects malformed fields."""
        valid = {
            "phase": "INIT_COMPLETE",
            "open_questions": [],
            "artifacts": ["skills/init-microstep.md"],
            "attempt_counts": {"init": 1},
            "audit_log": [{"phase_delta": "INIT_COMPLETE"}],
        }
        self.assertEqual(validate_ledger_state(valid), [])
        self.assertTrue(validate_ledger_state({**valid, "phase": "   "}))
        self.assertTrue(validate_ledger_state({**valid, "extra": True}))
        self.assertTrue(validate_ledger_state({**valid, "attempt_counts": {"init": True}}))
        self.assertTrue(validate_ledger_state({**valid, "attempt_counts": {"init": -1}}))

    def test_harness_step5_blocks_drift_history_and_malformed_ledger(self) -> None:
        """Step 5 blocks output drift, output history, and invalid Ledger snapshots."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = Path(tmp_dir) / "current.json"
            first = run_step(ledger_path=ledger)
            self.assertEqual(first["status"], "committed")

            drift_delta = {
                "phase_delta": "COMPLETE",
                "artifacts_added": [],
                "handoff_summary": "I remember we previously decided to finish.",
            }
            with patch("mprovenAI.harness.harness.init_handler", return_value=drift_delta):
                blocked_drift = run_step(ledger_path=ledger)
            self.assertEqual(blocked_drift["status"], "blocked")
            self.assertIn("stateful drift in output", blocked_drift["reason"])

            history_delta = {
                "phase_delta": "COMPLETE",
                "artifacts_added": [],
                "handoff_summary": "Summary referencing conversation history directly.",
            }
            with patch("mprovenAI.harness.harness.init_handler", return_value=history_delta):
                blocked_history = run_step(ledger_path=ledger)
            self.assertEqual(blocked_history["status"], "blocked")
            self.assertIn("conversation history in output", blocked_history["reason"])

            malformed_state: dict[str, Any] = {
                "phase": "INIT",
                "open_questions": [],
                "artifacts": [],
                "attempt_counts": {"init": -2},
                "audit_log": [],
            }
            blocked_ledger = run_step(state=malformed_state, ledger_path=ledger)
            self.assertEqual(blocked_ledger["status"], "blocked")
            self.assertIn("ledger validation failed", blocked_ledger["reason"])

            persisted = load_state(ledger_path=ledger)
            self.assertEqual(persisted["phase"], "INIT_COMPLETE")
            self.assertEqual(len(persisted["audit_log"]), 1)

    def test_negative_framing_order_and_payload_history_keys(self) -> None:
        """Framing hits return sorted terms and payload history checks nested slices."""
        hits = negative_framing_detector("Stop and avoid this; never repeat.")
        self.assertEqual(hits, ["avoid", "never", "stop"])

        key_hits = projected_payload_history_hits(
            {
                "step": "init",
                "ledger_slice": {"phase": "INIT", "chat_log": "raw"},
                "messages": [],
            }
        )
        self.assertEqual(key_hits, ["messages", "chat_log"])


class TestGateRatchetSeedAndRepoChecks(unittest.TestCase):
    """Verify gate-ratchet seed check and live repository gate checks."""

    def test_gate_ratchet_check_accepts_valid_and_rejects_invalid_records(self) -> None:
        """Gate ratchet validates promote_to_gate and keep_model_only review records."""
        promote = {
            "gap_description": "Model resolved ambiguous phase output.",
            "decision": "promote_to_gate",
            "rationale": "Deterministic validation enforces phase rules with zero tokens.",
            "target_gate": "validate_ledger_state",
            "scope_files": ["harness/validate.py", "tests/test_skill_and_gate_seed.py"],
        }
        keep_model = {
            "gap_description": "Model drafted new prose wording.",
            "decision": "keep_model_only",
            "rationale": "Creative wording stays model-driven while format checks stay gated.",
        }
        self.assertEqual(gate_ratchet_check(promote), [])
        self.assertEqual(gate_ratchet_check(keep_model), [])
        self.assertFalse(gate_ratchet_review_check(promote))

        self.assertTrue(gate_ratchet_check("not-a-mapping"))
        self.assertTrue(gate_ratchet_check({"decision": "promote_to_gate", "rationale": "ok"}))
        self.assertTrue(
            gate_ratchet_check(
                {
                    "gap_description": "Gap",
                    "decision": "promote_to_gate",
                    "rationale": "Deterministic rule ready.",
                    "target_gate": "my_gate",
                    "scope_files": [],
                }
            )
        )
        self.assertTrue(
            gate_ratchet_check(
                {
                    "gap_description": "Gap",
                    "decision": "keep_model_only",
                    "rationale": "I remember we agreed earlier.",
                }
            )
        )

    def test_live_repository_checks_and_granular_catalog_invariants(self) -> None:
        """Live repo skill contracts, HANDOFF.md, and granular catalog invariants pass cleanly."""
        self.assertFalse(check_skill_contracts())
        self.assertFalse(check_real_handoff_file())
        self.assertFalse(check_catalog_integrity())

        models_catalog = json.loads(Path("catalogs/models.json").read_text(encoding="utf-8"))
        active_models = [
            entry for entry in models_catalog["models"] if entry.get("status") == "active"
        ]
        self.assertEqual(active_models, [])
        self.assertFalse(Path("catalogs/choice.json").exists())


if __name__ == "__main__":
    unittest.main()
