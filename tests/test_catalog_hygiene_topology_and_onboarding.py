"""Unit tests for Milestone 5 Slice 5.8: catalog hygiene, topology parity, and onboarding."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import (
    CATALOG_ENTRY_ONBOARDING_SCHEMA_PATH,
    CATALOG_ONBOARDING_SCHEMA_PATH,
    META_CATALOG_PATH,
    audit_catalog_hygiene,
    load_catalog_payload,
    load_catalog_registry,
    validate_catalog_curation_action,
    validate_catalog_entry_onboarding,
    validate_catalog_onboarding_record,
    validate_harness_topology_parity,
)
from mprovenAI.harness.catalog_hygiene_checks.shard_loader import discover_catalog_paths
from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    module_boundary_check,
    static_security_scan,
)
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.harness import (
    build_execution_sequence,
    load_harnesses_catalog,
    resolve_harness_profile,
)
from mprovenAI.harness.run_gates import check_catalog_integrity, run_gates_from_catalog
from mprovenAI.harness.runtime_policy import (
    LOOP_TOPOLOGIES_CATALOG_PATH,
    load_loop_topologies_catalog,
    resolve_loop_topology,
)
from mprovenAI.harness.validate import load_schema, validate_payload


def _valid_catalog_onboarding_record(**overrides: Any) -> dict[str, Any]:
    """Build a valid candidate catalog onboarding record with optional overrides."""
    base: dict[str, Any] = {
        "catalog_file": "benchmarks.json",
        "schema_path": "catalogs/schemas/benchmarks.json",
        "collection_key": "benchmarks",
        "entry_id_field": "benchmark_id",
        "retention_class": "long_term_foundation",
        "allow_retirement": False,
        "curation_policy": {
            "max_recommended_lines": 400,
            "max_recommended_entries": 25,
            "split_strategy": "split_by_domain_category",
            "overlap_watch_targets": ["models.json"],
            "split_plan_note": "Split benchmark suites by domain once catalog expands.",
        },
        "entry_onboarding_requirements": {
            "require_schema_validation": True,
            "require_unique_id": True,
            "require_positive_framing": True,
            "require_secret_scan": True,
            "required_fields": ["benchmark_id", "status"],
            "cross_catalog_checks": [],
        },
        "owner_role": "developer",
        "single_responsibility_rationale": (
            "Stores standardized benchmark suites calibrating model eval priors."
        ),
        "schema_maturity": "provisional",
        "status": "draft",
    }
    base.update(overrides)
    return base


class TestHarnessTopologySingleSourceOfTruth(unittest.TestCase):
    """Verify harnesses.json retires inline execution_stages and enforces topology parity."""

    def test_harnesses_catalog_omits_inline_stages_and_resolves_from_loop_topologies(self) -> None:
        """All live harness profiles resolve execution stages solely via loop_topologies.json."""
        harnesses_data = json.loads(Path("catalogs/harnesses.json").read_text(encoding="utf-8"))
        harnesses_schema = load_schema(Path("catalogs/schemas/harnesses.json"))
        self.assertEqual(validate_payload(harnesses_data, harnesses_schema), [])
        self.assertIn(
            "default_loop_topology_id",
            harnesses_schema["properties"]["harnesses"]["items"]["required"],
        )
        self.assertNotIn(
            "execution_stages", harnesses_schema["properties"]["harnesses"]["items"]["properties"]
        )

        topologies, topo_errors = load_loop_topologies_catalog(LOOP_TOPOLOGIES_CATALOG_PATH)
        self.assertEqual(topo_errors, [])

        for entry in harnesses_data["harnesses"]:
            self.assertNotIn("execution_stages", entry)
            topo_id = entry["default_loop_topology_id"]
            self.assertIn(topo_id, topologies)
            profile, err = resolve_harness_profile(entry["harness_id"])
            self.assertIsNone(err)
            assert profile is not None
            seq, seq_err = build_execution_sequence(profile)
            self.assertIsNone(seq_err)
            self.assertEqual(list(seq), topologies[topo_id]["execution_stages"])

        # Schema rejects inline execution_stages on any harness profile.
        mutated = json.loads(json.dumps(harnesses_data))
        mutated["harnesses"][0]["execution_stages"] = ["load_state"]
        self.assertTrue(validate_payload(mutated, harnesses_schema))

    def test_runtime_and_parity_validator_fail_closed_on_topology_drift(self) -> None:
        """Inline stages, unknown topology IDs, status mismatch, and commit drift fail closed."""
        self.assertEqual(validate_harness_topology_parity(Path(".")), [])

        topologies, _ = load_loop_topologies_catalog()
        resolved, res_err = resolve_loop_topology(
            topologies,
            profile={"harness_id": "bad", "execution_stages": ["load_state"]},
        )
        self.assertIsNone(resolved)
        self.assertIn("execution_stages", str(res_err))

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            bad_harnesses = root / "harnesses.json"
            bad_topologies = root / "loop_topologies.json"
            bad_topologies.write_text(
                json.dumps(
                    {
                        "loop_topologies": [
                            {
                                "topology_id": "planned_no_approval",
                                "execution_stages": [
                                    "load_state",
                                    "project_context",
                                    "pre_call_gates",
                                    "invoke_handler",
                                    "post_call_gates",
                                ],
                                "commits_state": True,
                                "adaptive_defaults": {
                                    "contractible_stages": ["pre_call_gates"],
                                },
                                "status": "planned",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            bad_harnesses.write_text(
                json.dumps(
                    {
                        "harnesses": [
                            {
                                "harness_id": "bad_dev",
                                "harness_type": "dev",
                                "max_iterations": 5,
                                "loop_detection_threshold": 2,
                                "max_wall_clock_seconds": 60,
                                "human_approval_gate": True,
                                "stop_conditions": ["ledger_phase_complete"],
                                "filesystem_mount": "workspace_rw",
                                "execution_stages": ["load_state"],
                                "default_loop_topology_id": "planned_no_approval",
                                "approval_policy": {"mode": "always"},
                                "status": "active",
                            },
                            {
                                "harness_id": "missing_topo",
                                "harness_type": "dev",
                                "default_loop_topology_id": "ghost_topology",
                                "status": "planned",
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )

            _, loader_errors = load_harnesses_catalog(bad_harnesses)
            self.assertTrue(any("execution_stages" in item for item in loader_errors))

            parity_errors = validate_harness_topology_parity(
                root,
                harnesses_path=bad_harnesses,
                loop_topologies_path=bad_topologies,
            )
            joined = " | ".join(parity_errors)
            self.assertIn("commits_state=True", joined)
            self.assertIn("contractible_stages", joined)
            self.assertIn("retired inline execution_stages", joined)
            self.assertIn("non-active topology", joined)
            self.assertIn("human_approval_gate", joined)
            self.assertIn("ghost_topology", joined)


class TestCatalogOnboardingAndRetentionProtection(unittest.TestCase):
    """Verify catalog/entry onboarding gates, retention protection, and split metadata audits."""

    def test_meta_registry_and_onboarding_schemas_validate_and_protect_foundations(self) -> None:
        """meta.json registry, onboarding schemas, retention protection, and split audit pass."""
        for schema_path in (
            Path("catalogs/schemas/meta.json"),
            CATALOG_ONBOARDING_SCHEMA_PATH,
            CATALOG_ENTRY_ONBOARDING_SCHEMA_PATH,
        ):
            text = schema_path.read_text(encoding="utf-8")
            self.assertEqual(negative_framing_detector(text), [])
            self.assertEqual(stateful_drift_detector(text), [])
            schema = load_schema(schema_path)
            self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
            self.assertIs(schema["additionalProperties"], False)

        meta_text = META_CATALOG_PATH.read_text(encoding="utf-8")
        self.assertEqual(negative_framing_detector(meta_text), [])
        self.assertEqual(stateful_drift_detector(meta_text), [])

        registry, protected_classes, reg_errors = load_catalog_registry()
        self.assertEqual(reg_errors, [])
        self.assertEqual(protected_classes, {"protected_core", "long_term_foundation"})
        on_disk = {name for name, _ in discover_catalog_paths(Path("catalogs"))}
        self.assertEqual(set(registry), on_disk)

        report = audit_catalog_hygiene(Path("."))
        self.assertEqual(report["errors"], [])
        self.assertIn("models.json", report["protected_catalogs"])
        self.assertIn("model_capabilities.json", report["protected_catalogs"])
        self.assertIn("secrets.json", report["protected_catalogs"])
        self.assertIn("gates.json", report["protected_catalogs"])
        self.assertIn("loop_topologies.json", report["protected_catalogs"])
        self.assertIn("onboarding_presets.json", report["protected_catalogs"])
        self.assertIn("onboarding_profiles.json", report["protected_catalogs"])
        self.assertIn("roadmap_completed.json", report["protected_catalogs"])

        oversized_files = {item["catalog_file"] for item in report["oversized_catalogs"]}
        self.assertEqual(oversized_files, set())
        self.assertNotIn("roadmap.json", oversized_files)

    def test_long_term_retention_protection_blocks_retiring_protected_catalogs(self) -> None:
        """Curation actions never retire protected_core or long_term_foundation catalogs."""
        for protected_file in ("gates.json", "loop_topologies.json", "models.json", "secrets.json"):
            for action in ("retire", "remove"):
                result = validate_catalog_curation_action(
                    {"catalog_file": protected_file, "action": action}
                )
                self.assertEqual(result["status"], "blocked", f"{protected_file}:{action}")
                self.assertIs(result["retention_protected"], True)

        # Oversized operational catalogs allow split actions when split metadata is declared.
        split_tools = validate_catalog_curation_action(
            {"catalog_file": "tools.json", "action": "split"}
        )
        self.assertEqual(split_tools["status"], "allowed")

        # Unified catalogs reject split actions until a split_strategy and note are declared.
        split_principles = validate_catalog_curation_action(
            {"catalog_file": "principles.json", "action": "split"}
        )
        self.assertEqual(split_principles["status"], "blocked")

        # Ephemeral staging catalog with allow_retirement=true permits retirement cleanly.
        with tempfile.TemporaryDirectory() as tmp_dir:
            meta_copy = Path(tmp_dir) / "meta.json"
            meta_copy.write_text(
                json.dumps(
                    {
                        "protected_retention_classes": ["protected_core", "long_term_foundation"],
                        "catalog_registry": [
                            {
                                "catalog_file": "staging_batch.json",
                                "schema_path": "catalogs/schemas/staging_batch.json",
                                "collection_key": "items",
                                "entry_id_field": "id",
                                "retention_class": "ephemeral_staging",
                                "allow_retirement": True,
                                "onboarding_status": "validated",
                                "curation_policy": {
                                    "max_recommended_lines": 100,
                                    "max_recommended_entries": 10,
                                    "split_strategy": "keep_unified",
                                    "overlap_watch_targets": [],
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            retire_staging = validate_catalog_curation_action(
                {"catalog_file": "staging_batch.json", "action": "retire"},
                meta_path=meta_copy,
            )
            self.assertEqual(retire_staging["status"], "allowed")
            self.assertIs(retire_staging["retention_protected"], False)

    def test_catalog_and_entry_onboarding_validate_clean_and_block_invalid_candidates(self) -> None:
        """Catalog and entry onboarding catch schema, uniqueness, and cross-check errors."""
        # 1. Clean catalog record passes; protected catalog with allow_retirement=True fails.
        clean_cat = validate_catalog_onboarding_record(_valid_catalog_onboarding_record())
        self.assertEqual(clean_cat["status"], "validated")

        bad_cat_retire = validate_catalog_onboarding_record(
            _valid_catalog_onboarding_record(allow_retirement=True)
        )
        self.assertEqual(bad_cat_retire["status"], "blocked")

        bad_cat_overlap = validate_catalog_onboarding_record(
            _valid_catalog_onboarding_record(collection_key="models")
        )
        self.assertEqual(bad_cat_overlap["status"], "blocked")
        self.assertTrue(any("already owned" in err for err in bad_cat_overlap["errors"]))

        # 2. Clean planned model entry passes full schema + model_activation_gate onboarding.
        models_data, _err = load_catalog_payload(Path("catalogs/models.json"))
        assert models_data is not None
        candidate_model = json.loads(json.dumps(models_data["models"][0]))
        candidate_model["model_id"] = "local_gpu_onboard_candidate"
        candidate_model["status"] = "planned"

        clean_entry = validate_catalog_entry_onboarding(
            {
                "target_catalog": "models.json",
                "entry_id": "local_gpu_onboard_candidate",
                "target_status": "planned",
                "entry_payload": candidate_model,
                "provenance": {"submitted_by": "developer", "source": "batch_onboarding"},
                "capability_tags": ["json_schema"],
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            }
        )
        self.assertEqual(clean_entry["status"], "validated", clean_entry["errors"])

        # 3. Duplicate model_id, active cloud model missing secret://, and negative framing block.
        dup_entry = validate_catalog_entry_onboarding(
            {
                "target_catalog": "models.json",
                "entry_id": "local_ollama_qwen3_8_27b",
                "target_status": "planned",
                "entry_payload": models_data["models"][0],
                "provenance": {"submitted_by": "developer", "source": "manual_pr"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            }
        )
        self.assertEqual(dup_entry["status"], "blocked")
        self.assertTrue(any("duplicate" in err for err in dup_entry["errors"]))

        cloud_missing_secret = json.loads(json.dumps(candidate_model))
        cloud_missing_secret["model_id"] = "cloud_active_no_secret"
        cloud_missing_secret["status"] = "active"
        cloud_missing_secret["privacy_tier"] = "cloud_zero_retention"
        cloud_missing_secret["secret_ref"] = None
        blocked_cloud = validate_catalog_entry_onboarding(
            {
                "target_catalog": "models.json",
                "entry_id": "cloud_active_no_secret",
                "target_status": "active",
                "entry_payload": cloud_missing_secret,
                "provenance": {"submitted_by": "developer", "source": "manual_pr"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            }
        )
        self.assertEqual(blocked_cloud["status"], "blocked")
        self.assertTrue(any("secret://" in err for err in blocked_cloud["errors"]))

        # 4. Candidate gate referencing unknown tool_id blocks deterministically.
        bad_gate_entry = validate_catalog_entry_onboarding(
            {
                "target_catalog": "gates.json",
                "entry_id": "new_sample_gate",
                "target_status": "planned",
                "entry_payload": {
                    "check_id": "new_sample_gate",
                    "gate_type": "cli_tool",
                    "blocking": False,
                    "target_scope": ["src/**/*.py"],
                    "command_template": "sample-tool",
                    "on_fail_action": "report_warning",
                    "max_gate_retries": 0,
                    "tool_id": "unregistered_tool_xyz",
                    "status": "planned",
                    "description": "Candidate gate referencing unknown tool.",
                },
                "provenance": {"submitted_by": "developer", "source": "manual_pr"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            }
        )
        self.assertEqual(bad_gate_entry["status"], "blocked")
        self.assertTrue(any("unregistered_tool_xyz" in err for err in bad_gate_entry["errors"]))

    def test_audit_catalog_hygiene_flags_unregistered_and_oversized_without_split_plan(
        self,
    ) -> None:
        """audit_catalog_hygiene flags unregistered files and oversized catalogs lacking plans."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            (root / "catalogs" / "schemas").mkdir(parents=True)
            (root / "catalogs" / "rogue.json").write_text(
                json.dumps({"items": []}), encoding="utf-8"
            )
            (root / "catalogs" / "big.json").write_text(
                json.dumps({"items": [{"id": "a"}, {"id": "b"}, {"id": "c"}]}, indent=2),
                encoding="utf-8",
            )
            (root / "catalogs" / "schemas" / "big.json").write_text(
                json.dumps(
                    {
                        "$schema": "https://json-schema.org/draft/2020-12/schema",
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["items"],
                        "properties": {"items": {"type": "array"}},
                    }
                ),
                encoding="utf-8",
            )
            meta_path = root / "catalogs" / "meta.json"
            meta_path.write_text(
                json.dumps(
                    {
                        "protected_retention_classes": ["protected_core", "long_term_foundation"],
                        "catalog_registry": [
                            {
                                "catalog_file": "big.json",
                                "schema_path": "catalogs/schemas/big.json",
                                "collection_key": "items",
                                "entry_id_field": "id",
                                "retention_class": "curated_operational",
                                "allow_retirement": False,
                                "onboarding_status": "active",
                                "curation_policy": {
                                    "max_recommended_lines": 5,
                                    "max_recommended_entries": 2,
                                    "split_strategy": "keep_unified",
                                    "overlap_watch_targets": [],
                                    "split_plan_note": None,
                                },
                                "entry_onboarding_requirements": {
                                    "require_schema_validation": True,
                                    "require_unique_id": True,
                                    "require_positive_framing": True,
                                    "require_secret_scan": True,
                                    "required_fields": ["id"],
                                    "cross_catalog_checks": [],
                                },
                                "description": "Oversized test catalog.",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            report = audit_catalog_hygiene(root, meta_path=meta_path)
            joined = " | ".join(report["errors"])
            self.assertIn("rogue.json", joined)
            self.assertIn("exceeds curation bounds", joined)

    def test_entry_onboarding_covers_topologies_harnesses_skills_and_curation_edges(self) -> None:
        """Entry onboarding validates loop_topologies, harnesses, skills, and curation actions."""
        # 1. Valid candidate loop topology passes; mismatched commits_state blocks.
        topos = json.loads(LOOP_TOPOLOGIES_CATALOG_PATH.read_text(encoding="utf-8"))
        cand_topo = json.loads(json.dumps(topos["loop_topologies"][0]))
        cand_topo["topology_id"] = "candidate_six_step_variant"
        ok_topo = validate_catalog_entry_onboarding(
            {
                "target_catalog": "loop_topologies.json",
                "entry_id": "candidate_six_step_variant",
                "target_status": "active",
                "entry_payload": cand_topo,
                "provenance": {"submitted_by": "developer", "source": "manual_pr"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            }
        )
        self.assertEqual(ok_topo["status"], "validated", ok_topo["errors"])

        bad_topo = {**cand_topo, "topology_id": "bad_commit_topo", "commits_state": False}
        blocked_topo = validate_catalog_entry_onboarding(
            {
                "target_catalog": "loop_topologies.json",
                "entry_id": "bad_commit_topo",
                "target_status": "active",
                "entry_payload": bad_topo,
                "provenance": {"submitted_by": "developer", "source": "manual_pr"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            }
        )
        self.assertEqual(blocked_topo["status"], "blocked")

        # 2. Candidate harness passes when referencing active topology; unknown topology blocks.
        harnesses = json.loads(Path("catalogs/harnesses.json").read_text(encoding="utf-8"))
        cand_harness = json.loads(json.dumps(harnesses["harnesses"][0]))
        cand_harness["harness_id"] = "dev_sandbox_variant"
        ok_harness = validate_catalog_entry_onboarding(
            {
                "target_catalog": "harnesses.json",
                "entry_id": "dev_sandbox_variant",
                "target_status": "active",
                "entry_payload": cand_harness,
                "provenance": {"submitted_by": "developer", "source": "manual_pr"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            }
        )
        self.assertEqual(ok_harness["status"], "validated", ok_harness["errors"])

        bad_harness = {
            **cand_harness,
            "harness_id": "bad_harness_variant",
            "default_loop_topology_id": "missing_topo_id",
        }
        blocked_harness = validate_catalog_entry_onboarding(
            {
                "target_catalog": "harnesses.json",
                "entry_id": "bad_harness_variant",
                "target_status": "active",
                "entry_payload": bad_harness,
                "provenance": {"submitted_by": "developer", "source": "manual_pr"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            }
        )
        self.assertEqual(blocked_harness["status"], "blocked")

        # 3. Candidate inline skill passes skill_contracts_check during onboarding.
        skills, load_err = load_catalog_payload(Path("catalogs/skills.json"))
        self.assertIsNone(load_err)
        assert skills is not None
        cand_skill = json.loads(json.dumps(skills["skills"][0]))
        cand_skill["skill_id"] = "candidate-inline-skill"
        ok_skill = validate_catalog_entry_onboarding(
            {
                "target_catalog": "skills.json",
                "entry_id": "candidate-inline-skill",
                "target_status": "active",
                "entry_payload": cand_skill,
                "provenance": {"submitted_by": "developer", "source": "manual_pr"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            }
        )
        self.assertEqual(ok_skill["status"], "validated", ok_skill["errors"])

        # 4. Unsupported curation actions and unregistered catalogs block cleanly.
        self.assertEqual(
            validate_catalog_curation_action(
                {"catalog_file": "tools.json", "action": "unknown_action"}
            )["status"],
            "blocked",
        )
        self.assertEqual(
            validate_catalog_curation_action({"catalog_file": "missing.json", "action": "retire"})[
                "status"
            ],
            "blocked",
        )

    def test_boundaries_complexity_and_all_active_gates_pass(self) -> None:
        """Projection purity, adapter isolation, complexity cap, security scan, and gates pass."""
        self.assertEqual(module_boundary_check(Path(".")), [])
        scoped_py = [
            Path("src/mprovenAI/harness/catalog_hygiene.py"),
            *sorted(Path("src/mprovenAI/harness/catalog_hygiene_checks").glob("*.py")),
        ]
        self.assertEqual(complexity_cap_check(scoped_py, max_complexity=10), [])
        self.assertEqual(static_security_scan(scoped_py), [])
        self.assertFalse(check_catalog_integrity())
        self.assertFalse(
            run_gates_from_catalog(
                only_check_ids=(
                    "harness_topology_parity_check",
                    "catalog_onboarding_and_retention_gate",
                    "catalog_integrity_check",
                )
            )
        )


if __name__ == "__main__":
    unittest.main()
