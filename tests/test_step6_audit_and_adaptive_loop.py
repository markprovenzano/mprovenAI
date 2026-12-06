"""Unit tests for Milestone 4 Step 6 layout, adaptive loops, active gates, and PLAN retirement."""

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mprovenAI.harness.code_checks import (
    adr_presence_check,
    complexity_cap_check,
    lockfile_and_dependency_check,
    module_boundary_check,
    scan_text_for_secrets,
    secret_scan_repository,
    static_security_scan,
    validate_adr_file,
)
from mprovenAI.harness.gates import build_gate_ratchet_record
from mprovenAI.harness.harness import (
    build_execution_sequence,
    compute_step_reward,
    load_state,
    resolve_effective_max_iterations,
    resolve_harness_profile,
    run_loop,
    run_step,
)
from mprovenAI.harness.reflect_readme import (
    apply_reflection,
    load_relationships,
    summarize_catalog_status,
)
from mprovenAI.harness.reflect_readme import (
    main as reflect_main,
)
from mprovenAI.harness.run_gates import (
    check_catalog_integrity,
    domain_term_check,
    pr_metadata_check,
    run_gates_from_catalog,
    same_commit_source_of_truth_check,
)
from mprovenAI.harness.run_gates import (
    main as run_gates_main,
)


class TestAdaptiveGoalDrivenLoops(unittest.TestCase):
    """Verify dynamic goal-based stage expansion, contraction, and RL trajectory hooks."""

    def test_high_stakes_goal_expands_stages_and_preserves_safety_invariants(self) -> None:
        """High-stakes goals insert adversarial, approval, and telemetry stages cleanly."""
        dev_profile, err = resolve_harness_profile("dev")
        self.assertIsNone(err)
        assert dev_profile is not None

        expanded, seq_err = build_execution_sequence(
            dev_profile,
            goal={
                "complexity": "high_stakes",
                "require_gate_ratchet": True,
            },
        )
        self.assertIsNone(seq_err)
        self.assertIn("adversarial_review", expanded)
        self.assertIn("gate_ratchet_review", expanded)
        self.assertIn("human_approval_gate", expanded)
        self.assertIn("emit_telemetry", expanded)
        self.assertLess(expanded.index("pre_call_gates"), expanded.index("invoke_handler"))
        self.assertLess(expanded.index("invoke_handler"), expanded.index("adversarial_review"))
        self.assertLess(expanded.index("adversarial_review"), expanded.index("post_call_gates"))
        self.assertLess(expanded.index("post_call_gates"), expanded.index("gate_ratchet_review"))
        self.assertLess(expanded.index("human_approval_gate"), expanded.index("commit_state"))
        self.assertLess(expanded.index("commit_state"), expanded.index("emit_telemetry"))

    def test_read_only_and_minimal_goals_contract_stages_without_dropping_core_gates(self) -> None:
        """Read-only and minimal goals omit commit_state while keeping core deterministic gates."""
        dev_profile, _ = resolve_harness_profile("dev")
        assert dev_profile is not None

        contracted, err = build_execution_sequence(
            dev_profile,
            goal={"complexity": "minimal", "read_only": True},
        )
        self.assertIsNone(err)
        self.assertNotIn("commit_state", contracted)
        for core_stage in (
            "load_state",
            "project_context",
            "pre_call_gates",
            "invoke_handler",
            "post_call_gates",
        ):
            self.assertIn(core_stage, contracted)

    def test_effective_max_iterations_scales_with_goal_within_catalog_bounds(self) -> None:
        """Iteration limits expand for high_stakes, contract for minimal, and clamp overrides."""
        dev_profile, _ = resolve_harness_profile("dev")
        assert dev_profile is not None

        minimal_max = resolve_effective_max_iterations(dev_profile, goal={"complexity": "minimal"})
        standard_max = resolve_effective_max_iterations(
            dev_profile, goal={"complexity": "standard"}
        )
        high_max = resolve_effective_max_iterations(dev_profile, goal={"complexity": "high_stakes"})
        clamped_high = resolve_effective_max_iterations(
            dev_profile, goal={"max_iterations_override": 999}
        )
        self.assertLess(minimal_max, standard_max)
        self.assertGreater(high_max, standard_max)
        self.assertEqual(clamped_high, 40)

    def test_run_step_and_run_loop_execute_expanded_stages_and_emit_rl_trajectories(self) -> None:
        """Expanded step executes adversarial review, gate ratchet, approval, and telemetry."""
        telemetry_log: list[dict[str, Any]] = []
        ratchet = build_gate_ratchet_record(
            gap_description="Model resolved schema layout ambiguity.",
            decision="promote_to_gate",
            rationale="Deterministic validator enforces schema rules at zero token cost.",
            target_gate="structural_validator",
            scope_files=["src/mprovenAI/harness/validate.py"],
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = Path(tmp_dir) / "current.json"

            # Rejected adversarial challenge blocks ahead of commit.
            rejected = run_step(
                ledger_path=ledger,
                goal={"complexity": "high_stakes"},
                adversarial_reviewer=lambda _ctx: {
                    "approved": False,
                    "reason": "edge case unresolved",
                },
                approval_callback=lambda _payload: True,
            )
            self.assertEqual(rejected["status"], "blocked")
            self.assertIn("adversarial_review failed", rejected["reason"])
            self.assertLess(rejected["reward_signal"], 0.0)
            self.assertFalse(ledger.exists())

            # Full approved high-stakes loop completes and emits RL trajectory records.
            outcome = run_loop(
                ledger_path=ledger,
                goal={
                    "complexity": "high_stakes",
                    "require_gate_ratchet": True,
                },
                adversarial_reviewer=lambda _ctx: True,
                approval_callback=lambda _payload: True,
                telemetry_callback=lambda event: telemetry_log.append(dict(event)),
                ratchet_record=ratchet,
            )
            self.assertEqual(outcome["status"], "completed")
            self.assertEqual(outcome["stop_reason"], "ledger_phase_complete")
            self.assertEqual(outcome["iterations"], 2)
            self.assertEqual(len(outcome["trajectory"]), 2)
            self.assertEqual(len(telemetry_log), 2)
            self.assertGreater(outcome["trajectory"][0]["reward_signal"], 0.0)
            self.assertEqual(load_state(ledger)["phase"], "COMPLETE")

            # Read-only contracted step reviews without mutating disk.
            ro_ledger = Path(tmp_dir) / "readonly.json"
            ro_result = run_step(
                ledger_path=ro_ledger,
                goal={"complexity": "minimal", "read_only": True},
            )
            self.assertEqual(ro_result["status"], "reviewed")
            self.assertFalse(ro_ledger.exists())

        dev_profile, _ = resolve_harness_profile("dev")
        assert dev_profile is not None
        self.assertGreater(compute_step_reward(dev_profile, "committed"), 0.0)
        self.assertLess(compute_step_reward(dev_profile, "blocked", "human_approval_required"), 0.0)


class TestActivatedSecurityQualityAndGovernanceChecks(unittest.TestCase):
    """Verify newly activated security, dependency, boundary, complexity, ADR, and CI checks."""

    def test_secret_scanner_detects_credentials_and_passes_clean_text(self) -> None:
        """Secret pattern scanner catches AWS keys, GitHub PATs, and private key headers."""
        fake_aws = "".join(["AKIA", "0123456789ABCDEF"])
        fake_gh = "".join(["ghp_", "a" * 36])
        fake_pem = "".join(["-----BEGIN RSA ", "PRIVATE KEY-----"])
        self.assertEqual(scan_text_for_secrets("Clean repository documentation."), [])
        self.assertIn("aws_access_key", scan_text_for_secrets(f"key={fake_aws}"))
        self.assertIn("github_pat", scan_text_for_secrets(f"token={fake_gh}"))
        self.assertIn("private_key_block", scan_text_for_secrets(fake_pem))

    def test_code_checks_pass_on_live_repository_and_catch_violations(self) -> None:
        """Dependency, boundary, complexity, security, and ADR checks pass live and catch flaws."""
        self.assertEqual(lockfile_and_dependency_check(Path(".")), [])
        self.assertEqual(module_boundary_check(Path(".")), [])
        src_files = sorted(Path("src/mprovenAI").rglob("*.py"))
        self.assertEqual(complexity_cap_check(src_files, max_complexity=10), [])
        self.assertEqual(static_security_scan(src_files), [])
        for adr_file in sorted(Path("docs/adr").glob("*.md")):
            self.assertEqual(validate_adr_file(adr_file), [], str(adr_file))

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            bad_security = root / "unsafe.py"
            bad_security.write_text("eval('1+1')\n", encoding="utf-8")
            self.assertTrue(static_security_scan([bad_security]))

            bad_complex = root / "complex.py"
            branches = "\n".join(f"    if x == {i}:\n        return {i}" for i in range(12))
            bad_complex.write_text(
                f"def many(x: int) -> int:\n{branches}\n    return -1\n", encoding="utf-8"
            )
            self.assertTrue(complexity_cap_check([bad_complex], max_complexity=10))

            proj_dir = root / "src" / "mprovenAI" / "projection"
            proj_dir.mkdir(parents=True)
            (proj_dir / "bad_proj.py").write_text(
                "from mprovenAI.harness import gates\n", encoding="utf-8"
            )
            self.assertTrue(module_boundary_check(root))

            self.assertTrue(
                adr_presence_check(
                    {
                        "hard_to_reverse": True,
                        "surprising_behavior": True,
                        "real_tradeoff": True,
                    }
                )
            )
            self.assertFalse(
                adr_presence_check(
                    {
                        "hard_to_reverse": True,
                        "surprising_behavior": True,
                        "real_tradeoff": True,
                        "adr_ref": "docs/adr/0002-src-layout-and-adaptive-catalog-harness.md",
                    }
                )
            )

    def test_cli_tool_and_ci_policy_gates_execute_dynamically(self) -> None:
        """run_gates_from_catalog executes cli_tool and validates ci_policy workflow markers."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            wf_dir = root / ".github" / "workflows"
            wf_dir.mkdir(parents=True)
            (wf_dir / "gates.yml").write_text(
                "steps:\n  - run: coverage report --fail-under=80\n",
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
                                "check_id": "compile_ok",
                                "gate_type": "cli_tool",
                                "blocking": True,
                                "target_scope": [],
                                "command_template": "python -c \"print('ok')\"",
                                "on_fail_action": "block_commit",
                                "max_gate_retries": 0,
                                "status": "active",
                            },
                            {
                                "check_id": "coverage_ci_policy",
                                "gate_type": "ci_policy",
                                "blocking": True,
                                "target_scope": [".github/workflows/*.yml"],
                                "command_template": "coverage report --fail-under=80",
                                "on_fail_action": "block_merge",
                                "max_gate_retries": 0,
                                "required_workflow_markers": ["--fail-under=80"],
                                "status": "active",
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


class TestSrcLayoutCatalogCompletenessAndPlanRetirement(unittest.TestCase):
    """Verify src/ layout cleanup, complete catalog schema coverage, and PLAN.md retirement."""

    def test_legacy_root_directories_removed_and_all_catalogs_schema_validated(self) -> None:
        """Root harness/, projection/, and ledger/schema.json are migrated and all catalogs pass."""
        self.assertFalse(Path("harness").exists())
        self.assertFalse(Path("projection").exists())
        self.assertFalse(Path("ledger/schema.json").exists())
        self.assertTrue(Path("src/mprovenAI/harness/harness.py").is_file())
        self.assertTrue(Path("src/mprovenAI/projection/project.py").is_file())
        self.assertTrue(Path("catalogs/schemas/ledger.json").is_file())

        expected_catalogs = {
            "failures.json",
            "file_relationships.json",
            "gates.json",
            "harnesses.json",
            "input_formats.json",
            "memory.json",
            "meta.json",
            "models.json",
            "output_formats.json",
            "principles.json",
            "resilience.json",
            "roles.json",
            "routers.json",
            "secrets.json",
            "skills.json",
            "telemetry.json",
            "templates.json",
            "tools.json",
        }
        actual_catalogs = {path.name for path in Path("catalogs").glob("*.json")}
        self.assertTrue(expected_catalogs.issubset(actual_catalogs))
        self.assertFalse(check_catalog_integrity())

    def test_plan_md_is_concise_pointer_and_reflection_reads_catalogs(self) -> None:
        """PLAN.md is a concise pointer and reflect_readme summarizes live catalog counts."""
        plan_text = Path("PLAN.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(plan_text.splitlines()), 25)
        self.assertIn("docs/architecture.md", plan_text)
        self.assertIn("catalogs/", plan_text)
        self.assertIn("GitHub Issues", plan_text)

        self.assertFalse(
            same_commit_source_of_truth_check(["new:src/mprovenAI/x.py", "docs/architecture.md"])
        )
        self.assertFalse(
            same_commit_source_of_truth_check(["new:src/mprovenAI/x.py", "catalogs/tools.json"])
        )

        summary = summarize_catalog_status(Path("catalogs/gates.json"))
        self.assertIn("active", summary)
        self.assertIn("planned", summary)

        with tempfile.TemporaryDirectory() as tmp_dir:
            readme_out = Path(tmp_dir) / "README.md"
            self.assertTrue(
                apply_reflection("catalogs/gates.json", str(readme_out), "reflect_status")
            )
            self.assertIn("mprovenAI.harness.run_gates", readme_out.read_text(encoding="utf-8"))
            self.assertFalse(
                apply_reflection("catalogs/gates.json", str(readme_out), "unknown_action")
            )
            with self.assertRaises(SystemExit):
                apply_reflection(
                    str(Path(tmp_dir) / "missing.json"), str(readme_out), "reflect_status"
                )

        self.assertTrue(load_relationships())
        self.assertEqual(load_relationships(Path("nonexistent_relationships.json")), [])
        self.assertIn(
            "docs/architecture.md", summarize_catalog_status(Path("docs/architecture.md"))
        )

        with (
            patch("mprovenAI.harness.reflect_readme.load_relationships", return_value=[]),
            redirect_stdout(io.StringIO()) as buf,
        ):
            reflect_main()
        self.assertIn("No reflection targets applied", buf.getvalue())


class TestEndToEndGateRunnerAndCodeCheckEdgeCases(unittest.TestCase):
    """Exercise full catalog gate runner and edge cases across code_checks and run_gates."""

    def test_live_run_gates_main_executes_all_active_gates_cleanly(self) -> None:
        """Full live run_gates_main() executes all 33 active catalog gates and returns 0."""
        with redirect_stdout(io.StringIO()) as buf:
            exit_code = run_gates_main()
        self.assertEqual(exit_code, 0, buf.getvalue())
        self.assertIn("PASS secret_scan", buf.getvalue())
        self.assertIn("PASS lockfile_check", buf.getvalue())
        self.assertIn("PASS module_boundary_check", buf.getvalue())
        self.assertIn("PASS complexity_cap", buf.getvalue())
        self.assertIn("PASS static_security_scan", buf.getvalue())
        self.assertIn("PASS build_and_artifact_verification", buf.getvalue())
        self.assertIn("PASS adr_presence_check", buf.getvalue())

    def test_secret_scan_repository_flags_leaks_and_handles_gitleaks_exit(self) -> None:
        """Repository secret scanner catches leaked tokens and surfaces gitleaks failures."""
        fake_key = "".join(["AKIA", "9876543210ABCDEF"])
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            (root / "clean.txt").write_text("Affirmative clean text.\n", encoding="utf-8")
            (root / ".git").mkdir()
            (root / ".git" / "ignored.txt").write_text(fake_key, encoding="utf-8")
            (root / "image.png").write_bytes(b"\x89PNG\r\n")

            with patch("mprovenAI.harness.code_checks.shutil.which", return_value=None):
                self.assertEqual(secret_scan_repository(root), [])

            (root / "leak.env").write_text(f"KEY={fake_key}\n", encoding="utf-8")
            with patch("mprovenAI.harness.code_checks.shutil.which", return_value=None):
                findings = secret_scan_repository(root)
            self.assertTrue(any("leak.env" in item for item in findings))

            (root / "leak.env").unlink()
            failed_proc = subprocess.CompletedProcess(
                args=["gitleaks"], returncode=1, stdout="", stderr="leak detected"
            )
            with (
                patch("mprovenAI.harness.code_checks.shutil.which", return_value="gitleaks"),
                patch("mprovenAI.harness.code_checks.subprocess.run", return_value=failed_proc),
            ):
                gl_findings = secret_scan_repository(root)
            self.assertTrue(any("gitleaks: exit=1" in item for item in gl_findings))

    def test_code_checks_cover_dependency_boundary_security_and_adr_failure_branches(self) -> None:
        """Defensive code checks flag missing metadata, bad imports, unsafe calls, and bad ADRs."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)

            self.assertTrue(lockfile_and_dependency_check(root))
            (root / "pyproject.toml").write_text("[invalid toml", encoding="utf-8")
            self.assertTrue(lockfile_and_dependency_check(root))

            (root / "pyproject.toml").write_text(
                '[project]\nname = "demo"\nversion = "0.1.0"\n'
                'dependencies = ["requests>=2.0"]\n'
                '[dependency-groups]\ndev = ["ruff>=0.6"]\n',
                encoding="utf-8",
            )
            src_pkg = root / "src" / "mprovenAI" / "harness"
            src_pkg.mkdir(parents=True)
            (src_pkg / "mod.py").write_text(
                "import unknown_third_party_pkg\nimport adapters.secret\n",
                encoding="utf-8",
            )
            dep_errors = lockfile_and_dependency_check(root)
            self.assertTrue(any("missing [build-system]" in err for err in dep_errors))
            self.assertTrue(any("unknown_third_party_pkg" in err for err in dep_errors))

            boundary_errors = module_boundary_check(root)
            self.assertTrue(any("forbidden adapter import" in err for err in boundary_errors))

            unsafe_py = root / "unsafe_calls.py"
            unsafe_py.write_text(
                "import pickle, subprocess, yaml\n"
                "pickle.loads(b'')\n"
                "yaml.load('a: 1')\n"
                "subprocess.run(['echo'], shell=True)\n",
                encoding="utf-8",
            )
            sec_hits = static_security_scan([unsafe_py])
            self.assertEqual(len(sec_hits), 3)

            bad_adr = root / "bad-name.md"
            bad_adr.write_text("# Incomplete ADR\n", encoding="utf-8")
            adr_errors = validate_adr_file(bad_adr)
            self.assertGreaterEqual(len(adr_errors), 5)

    def test_run_gates_cli_tool_ci_policy_domain_term_and_pr_metadata_error_paths(self) -> None:
        """Error paths for cli_tool, ci_policy, domain_term_check, and pr_metadata fail closed."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            failures_path = root / "failures.json"
            failures_path.write_text(json.dumps({"failures": []}), encoding="utf-8")

            bad_gates = root / "gates.json"
            bad_gates.write_text(
                json.dumps(
                    {
                        "gates": [
                            {
                                "check_id": "bad_cli_exit",
                                "gate_type": "cli_tool",
                                "blocking": True,
                                "target_scope": [],
                                "command_template": 'python -c "import sys; sys.exit(2)"',
                                "status": "active",
                            },
                            {
                                "check_id": "missing_cli_cmd",
                                "gate_type": "cli_tool",
                                "blocking": True,
                                "target_scope": [],
                                "command_template": "",
                                "status": "active",
                            },
                            {
                                "check_id": "missing_wf_dir",
                                "gate_type": "ci_policy",
                                "blocking": True,
                                "target_scope": [],
                                "required_workflow_markers": ["expected_marker"],
                                "status": "active",
                            },
                            {
                                "check_id": "missing_markers_cfg",
                                "gate_type": "ci_policy",
                                "blocking": True,
                                "target_scope": [],
                                "status": "active",
                            },
                            {
                                "check_id": "unknown_python_runner",
                                "gate_type": "python_check",
                                "blocking": True,
                                "target_scope": [],
                                "status": "active",
                            },
                            {
                                "check_id": "unknown_gate_type",
                                "gate_type": "mystery_type",
                                "blocking": True,
                                "target_scope": [],
                                "status": "active",
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with redirect_stdout(io.StringIO()) as buf:
                rc = run_gates_from_catalog(
                    gates_path=bad_gates,
                    failures_path=failures_path,
                    base_dir=root,
                )
            self.assertEqual(rc, 1)
            self.assertIn("HIT bad_cli_exit", buf.getvalue())
            self.assertIn("HIT missing_wf_dir", buf.getvalue())
            self.assertIn("HIT unknown_python_runner", buf.getvalue())
            self.assertIn("HIT unknown_gate_type", buf.getvalue())

            self.assertTrue(domain_term_check([root / "doc.md"], root / "missing_glossary.md"))
            (root / "GLOSSARY.md").write_text("**Defined Term**\n", encoding="utf-8")
            (root / "doc.md").write_text("**Undefined Domain Term**\n", encoding="utf-8")
            self.assertTrue(domain_term_check([root / "doc.md"], root / "GLOSSARY.md"))
            self.assertTrue(pr_metadata_check("wip", "## Summary"))


if __name__ == "__main__":
    unittest.main()
