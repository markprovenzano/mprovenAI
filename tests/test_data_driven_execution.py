"""Unit tests for Milestone 4 Step 4 defensive data-driven gate and skill execution."""

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from mprovenAI.harness.run_gates import (
    check_skill_contracts,
    evaluate_gate_on_payload,
    evaluate_regex_exclusion,
    failure_mode_safeguard_check,
    load_failures_catalog,
    load_gates_catalog,
    load_output_format_rules,
    load_router_ids,
    multi_source_pipeline_check,
    output_format_selection_check,
    run_gates_from_catalog,
)
from mprovenAI.harness.skills import (
    core_skill_names,
    load_skill_summary,
    load_skills_catalog_with_errors,
    resolve_skill_path,
    resolve_step_skills,
)


class TestDefensiveCatalogLoaders(unittest.TestCase):
    """Verify catalog loaders handle missing, malformed, and partial JSON gracefully."""

    def test_load_gates_catalog_handles_missing_malformed_and_partial_entries(self) -> None:
        """Missing files, bad JSON, and incomplete entries report errors without crashing."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)

            gates, errors = load_gates_catalog(root / "missing.json")
            self.assertEqual(gates, [])
            self.assertTrue(errors)

            malformed = root / "malformed.json"
            malformed.write_text("{not valid json", encoding="utf-8")
            gates, errors = load_gates_catalog(malformed)
            self.assertEqual(gates, [])
            self.assertTrue(errors)

            wrong_root = root / "wrong_root.json"
            wrong_root.write_text("[]", encoding="utf-8")
            gates, errors = load_gates_catalog(wrong_root)
            self.assertEqual(gates, [])
            self.assertTrue(errors)

            partial = root / "partial.json"
            partial.write_text(
                json.dumps(
                    {
                        "gates": [
                            "bad-item",
                            {"gate_type": "regex_exclusion"},
                            {"check_id": "missing_type"},
                            {
                                "check_id": "valid_rule",
                                "gate_type": "regex_exclusion",
                                "blocking": True,
                                "target_scope": [],
                                "status": "active",
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            gates, errors = load_gates_catalog(partial)
            self.assertEqual(len(gates), 1)
            self.assertEqual(gates[0]["check_id"], "valid_rule")
            self.assertEqual(len(errors), 3)

    def test_load_failures_catalog_handles_missing_malformed_and_partial_entries(self) -> None:
        """Failure catalog loader surfaces errors defensively while keeping valid entries."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)

            failures, errors = load_failures_catalog(root / "missing.json")
            self.assertEqual(failures, [])
            self.assertTrue(errors)

            malformed = root / "bad.json"
            malformed.write_text("{broken", encoding="utf-8")
            failures, errors = load_failures_catalog(malformed)
            self.assertEqual(failures, [])
            self.assertTrue(errors)

            partial = root / "partial.json"
            partial.write_text(
                json.dumps(
                    {
                        "failures": [
                            123,
                            {"severity": "high"},
                            {
                                "failure_id": "missing_handoff",
                                "trigger_condition": "Missing summary.",
                                "recovery_action": "block_step",
                                "severity": "high",
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            failures, errors = load_failures_catalog(partial)
            self.assertEqual(len(failures), 1)
            self.assertEqual(failures[0]["failure_id"], "missing_handoff")
            self.assertEqual(len(errors), 2)

    def test_granular_format_and_router_loaders_handle_missing_files_gracefully(self) -> None:
        """Output format and router loaders degrade safely on missing or malformed JSON."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            missing = Path(tmp_dir) / "absent.json"
            self.assertEqual(load_output_format_rules(missing), {})
            self.assertEqual(load_router_ids(missing), set())
            self.assertTrue(
                output_format_selection_check(
                    {"recipient": "human", "format": "state_of_union_card"},
                    formats_path=missing,
                )
            )
            self.assertTrue(
                multi_source_pipeline_check(
                    {
                        "sources": [{"source_id": "a", "order": 0, "content": "ok"}],
                        "router": "litellm",
                    },
                    routers_path=missing,
                )
            )


class TestDynamicRuleExecution(unittest.TestCase):
    """Verify dynamic execution of JSON-defined gate and failure rules."""

    def test_custom_regex_exclusion_and_schema_validation_gates_run_dynamically(self) -> None:
        """Catalog-defined regex and schema gates evaluate target files with zero Python edits."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            (root / "docs").mkdir()
            (root / "schemas").mkdir()
            (root / "data").mkdir()

            (root / "docs" / "clean.md").write_text(
                "Affirmative specification.\n", encoding="utf-8"
            )
            (root / "schemas" / "item.json").write_text(
                json.dumps(
                    {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["name"],
                        "properties": {"name": {"type": "string", "minLength": 1}},
                    }
                ),
                encoding="utf-8",
            )
            (root / "data" / "valid.json").write_text(
                json.dumps({"name": "ok"}),
                encoding="utf-8",
            )

            failures_path = root / "failures.json"
            failures_path.write_text(
                json.dumps(
                    {
                        "failures": [
                            {
                                "failure_id": "custom_token_leak",
                                "trigger_condition": "Matched forbidden token.",
                                "recovery_action": "block_commit",
                                "severity": "high",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            gates_path = root / "gates.json"
            gates_path.write_text(
                json.dumps(
                    {
                        "gates": [
                            {
                                "check_id": "custom_regex_rule",
                                "gate_type": "regex_exclusion",
                                "blocking": True,
                                "target_scope": ["docs/*.md"],
                                "patterns": [r"FORBIDDEN_TOKEN"],
                                "failure_id": "custom_token_leak",
                                "status": "active",
                            },
                            {
                                "check_id": "custom_schema_rule",
                                "gate_type": "schema_validation",
                                "blocking": True,
                                "target_scope": ["data/*.json"],
                                "schema_ref": "schemas/item.json",
                                "status": "active",
                            },
                            {
                                "check_id": "planned_future_rule",
                                "gate_type": "cli_tool",
                                "blocking": False,
                                "target_scope": ["**/*"],
                                "status": "planned",
                            },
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
                0,
            )

            (root / "docs" / "dirty.md").write_text("Contains FORBIDDEN_TOKEN.\n", encoding="utf-8")
            self.assertEqual(
                run_gates_from_catalog(
                    gates_path=gates_path,
                    failures_path=failures_path,
                    base_dir=root,
                ),
                1,
            )

            (root / "docs" / "dirty.md").unlink()
            (root / "data" / "bad.json").write_text(
                json.dumps({"name": "ok", "extra": True}),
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

    def test_invalid_regex_non_blocking_hit_and_malformed_catalog_never_crash_loop(self) -> None:
        """Bad regexes, non-blocking warnings, and unreadable catalogs degrade without crashing."""
        hits = evaluate_regex_exclusion({"patterns": ["[unclosed"]}, "sample text")
        self.assertTrue(any("invalid regex pattern" in hit for hit in hits))

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            (root / "note.txt").write_text("WARN_ME", encoding="utf-8")
            failures_path = root / "failures.json"
            failures_path.write_text(json.dumps({"failures": []}), encoding="utf-8")
            gates_path = root / "gates.json"
            gates_path.write_text(
                json.dumps(
                    {
                        "gates": [
                            {
                                "check_id": "advisory_regex",
                                "gate_type": "regex_exclusion",
                                "blocking": False,
                                "target_scope": ["note.txt"],
                                "patterns": ["WARN_ME"],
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
                0,
            )

            bad_gates = root / "broken_gates.json"
            bad_gates.write_text("{broken json", encoding="utf-8")
            self.assertEqual(
                run_gates_from_catalog(
                    gates_path=bad_gates,
                    failures_path=failures_path,
                    base_dir=root,
                ),
                1,
            )

    def test_evaluate_gate_on_payload_dispatches_regex_schema_and_python_checks(self) -> None:
        """Payload evaluator dispatches regex_exclusion, schema_validation, and python rules."""
        regex_gate: dict[str, Any] = {
            "check_id": "custom_regex",
            "gate_type": "regex_exclusion",
            "patterns": [r"SECRET_\d+"],
        }
        self.assertEqual(evaluate_gate_on_payload(regex_gate, {"msg": "clean text"}), [])
        self.assertTrue(evaluate_gate_on_payload(regex_gate, {"msg": "found SECRET_42"}))

        schema_gate: dict[str, Any] = {
            "check_id": "structural_validator",
            "gate_type": "schema_validation",
            "schema_ref": "catalogs/schemas/step_decision.json",
        }
        valid_delta = {
            "phase_delta": "INIT_COMPLETE",
            "artifacts_added": [],
            "handoff_summary": "Outcome: completed cleanly.",
        }
        self.assertEqual(evaluate_gate_on_payload(schema_gate, valid_delta), [])
        self.assertTrue(evaluate_gate_on_payload(schema_gate, {**valid_delta, "extra": 1}))

        python_gate: dict[str, Any] = {
            "check_id": "output_format_selection_check",
            "gate_type": "python_check",
        }
        self.assertEqual(
            evaluate_gate_on_payload(
                python_gate,
                {"recipient": "human", "format": "state_of_union_card"},
            ),
            [],
        )
        self.assertTrue(
            evaluate_gate_on_payload(
                python_gate,
                {"recipient": "human", "format": "compact_ledger_delta"},
            )
        )

        unknown_gate: dict[str, Any] = {
            "check_id": "mystery_gate",
            "gate_type": "unknown_type",
        }
        self.assertTrue(evaluate_gate_on_payload(unknown_gate, {}))

    def test_failure_mode_safeguard_executes_rules_from_failures_catalog_and_fails_closed(
        self,
    ) -> None:
        """Failure safeguard evaluates active JSON rules and fails closed on corrupt catalogs."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            custom_failures = root / "failures.json"
            custom_failures.write_text(
                json.dumps(
                    {
                        "failures": [
                            {
                                "failure_id": "missing_owner",
                                "trigger_condition": "Payload requires owner.",
                                "recovery_action": "block_step",
                                "severity": "high",
                                "status": "active",
                                "check_type": "required_field",
                                "field": "owner",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            self.assertFalse(
                failure_mode_safeguard_check({"owner": "user-1"}, failures_path=custom_failures)
            )
            self.assertTrue(failure_mode_safeguard_check({}, failures_path=custom_failures))

            corrupt_failures = root / "corrupt.json"
            corrupt_failures.write_text("{invalid", encoding="utf-8")
            self.assertTrue(
                failure_mode_safeguard_check(
                    {"handoff_summary": "Outcome: ok."},
                    failures_path=corrupt_failures,
                )
            )


class TestCatalogDrivenSkills(unittest.TestCase):
    """Verify harness/skills.py resolves skills from catalogs/skills.json defensively."""

    def test_skills_resolve_purely_from_catalog_without_hardcoded_core_directory(self) -> None:
        """Core and step skills load from arbitrary catalog paths with zero directory globbing."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            core_file = root / "custom-core.md"
            step_file = root / "custom-step.md"
            catalog_file = root / "skills.json"

            core_file.write_text(
                "# Core Skill: Custom Core\n\n"
                "## Purpose\nKeep behavior deterministic.\n\n"
                "## Context Projection Requirements\n- Read projected slice.\n\n"
                "## Exit Condition\nEmit deterministic output.\n",
                encoding="utf-8",
            )
            step_file.write_text(
                "# Skill: Custom Step\n\n"
                "- Skill ID: `custom-step`\n"
                "- Version: `1.0.0`\n"
                "- Step: `review`\n"
                "- Output Schema: `catalogs/schemas/step_decision.json`\n"
                "- Inherited Core Skills: `custom-core`\n\n"
                "## Purpose\nReview projected Ledger slice cleanly.\n\n"
                "## Context Projection Requirements\n- Read projected slice.\n\n"
                "## Exit Condition\nEmit schema-valid review decision.\n",
                encoding="utf-8",
            )
            catalog_file.write_text(
                json.dumps(
                    {
                        "skills": [
                            {
                                "skill_id": "custom-core",
                                "description": "Keep behavior deterministic.",
                                "file_path": str(core_file),
                                "is_core": True,
                            },
                            {
                                "skill_id": "custom-step",
                                "description": "Review projected slice.",
                                "file_path": str(step_file),
                                "is_core": False,
                                "steps": ["review"],
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )

            self.assertEqual(core_skill_names(catalog_file), ("custom-core",))
            self.assertEqual(resolve_step_skills("review", catalog_file), ("custom-step",))
            self.assertEqual(resolve_skill_path("custom-core", catalog_file), core_file)
            self.assertEqual(resolve_skill_path("custom-step", catalog_file), step_file)
            summary = load_skill_summary("custom-step", catalog_file)
            self.assertIn("custom-step (v1.0.0):", summary)
            self.assertFalse(check_skill_contracts(catalog_path=catalog_file))

    def test_malformed_skills_catalog_reports_errors_without_crashing(self) -> None:
        """Missing or corrupt skills.json degrades safely and flags check_skill_contracts."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            bad_catalog = Path(tmp_dir) / "skills.json"
            bad_catalog.write_text("{corrupt", encoding="utf-8")

            entries, errors = load_skills_catalog_with_errors(bad_catalog)
            self.assertEqual(entries, [])
            self.assertTrue(errors)
            self.assertEqual(core_skill_names(bad_catalog), ())
            self.assertEqual(resolve_step_skills("init", bad_catalog), ())
            self.assertTrue(check_skill_contracts(catalog_path=bad_catalog))


if __name__ == "__main__":
    unittest.main()
