"""Unit tests for Milestone 5 Slice 5.8: catalog hygiene, dynamic ADR options, and onboarding."""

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
    load_catalog_registry,
    validate_catalog_curation_action,
    validate_catalog_entry_onboarding,
    validate_catalog_onboarding_record,
    validate_harness_topology_parity,
)
from mprovenAI.harness.code_checks import (
    ADRS_CATALOG_PATH,
    complexity_cap_check,
    list_adr_selectable_options,
    module_boundary_check,
    resolve_adr_option,
    resolve_adr_selectable_options,
    static_security_scan,
    validate_adrs_catalog_sync,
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


class TestDynamicAdrOptionCatalogResolution(unittest.TestCase):
    """Verify dynamic catalog-derived ADR option resolution scales without manual list edits."""

    def test_live_adrs_use_dynamic_catalog_resolution_without_hardcoded_lists(self) -> None:
        """ADRs 0001-0003 omit hardcoded selectable_option_ids and resolve all options live."""
        adrs_data = json.loads(ADRS_CATALOG_PATH.read_text(encoding="utf-8"))
        adrs_schema = load_schema(Path("catalogs/schemas/adrs.json"))
        self.assertEqual(validate_payload(adrs_data, adrs_schema), [])
        self.assertEqual(validate_adrs_catalog_sync(Path(".")), [])

        for adr in adrs_data["adrs"]:
            for binding in adr["option_catalogs"]:
                self.assertEqual(binding["option_resolution_mode"], "catalog_eligible")
                self.assertNotIn("selectable_option_ids", binding)
                options, err = list_adr_selectable_options(adr["adr_id"], binding["topic_id"])
                self.assertIsNone(err)
                self.assertIn(binding["default_option_id"], options)
                self.assertGreaterEqual(len(options), 3)

    def test_new_catalog_entry_becomes_selectable_without_editing_adrs_json(self) -> None:
        """Adding an entry to a backing catalog immediately exposes it to resolve_adr_option."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            (root / "docs" / "adr").mkdir(parents=True)
            (root / "catalogs" / "schemas").mkdir(parents=True)
            (root / "docs" / "adr" / "0001-demo.md").write_text(
                "# ADR 0001\n\n- Status: Proposed\n\n"
                "## ADR Trigger Criteria Assessment\nOk\n\n"
                "## Context\nUses catalogs/items.json\n\n"
                "## Alternatives Considered\nA\n\n## Consequences\nC\n",
                encoding="utf-8",
            )
            schema_obj = {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "additionalProperties": False,
                "required": ["items"],
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["id", "status"],
                            "properties": {
                                "id": {"type": "string", "minLength": 1},
                                "status": {"type": "string", "enum": ["active", "planned"]},
                                "onboarding_status": {"type": "string"},
                            },
                        },
                    }
                },
            }
            (root / "catalogs" / "schemas" / "items.json").write_text(
                json.dumps(schema_obj), encoding="utf-8"
            )
            items_path = root / "catalogs" / "items.json"
            items_path.write_text(
                json.dumps(
                    {
                        "items": [
                            {"id": "base_opt", "status": "active"},
                            {"id": "planned_opt", "status": "planned"},
                            {"id": "draft_opt", "status": "planned", "onboarding_status": "draft"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            adrs_path = root / "catalogs" / "adrs.json"
            adrs_path.write_text(
                json.dumps(
                    {
                        "adrs": [
                            {
                                "adr_id": "0001",
                                "title": "Dynamic Option Resolution",
                                "file_path": "docs/adr/0001-demo.md",
                                "document_status": "proposed",
                                "review_disposition": "catalog_backed",
                                "revisit_triggers": [],
                                "revisit_owner_role": "developer",
                                "schema_maturity": "provisional",
                                "option_catalogs": [
                                    {
                                        "topic_id": "dynamic_items",
                                        "catalog_path": "catalogs/items.json",
                                        "schema_path": "catalogs/schemas/items.json",
                                        "collection_key": "items",
                                        "option_id_field": "id",
                                        "default_option_id": "base_opt",
                                        "option_resolution_mode": "catalog_eligible",
                                        "allowed_statuses": ["active", "planned"],
                                        "selection_mode": "rl_tunable",
                                        "description": "Dynamic eligible option set.",
                                    },
                                    {
                                        "topic_id": "active_only_items",
                                        "catalog_path": "catalogs/items.json",
                                        "schema_path": "catalogs/schemas/items.json",
                                        "collection_key": "items",
                                        "option_id_field": "id",
                                        "default_option_id": "base_opt",
                                        "option_resolution_mode": "catalog_active",
                                        "selection_mode": "profile_override",
                                        "description": "Active-only dynamic option set.",
                                    },
                                ],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            self.assertEqual(validate_adrs_catalog_sync(root, adrs_catalog_path=adrs_path), [])
            eligible, err = list_adr_selectable_options(
                "0001", "dynamic_items", base_dir=root, adrs_catalog_path=adrs_path
            )
            self.assertIsNone(err)
            self.assertEqual(eligible, ["base_opt", "planned_opt"])

            active_only, active_err = list_adr_selectable_options(
                "0001", "active_only_items", base_dir=root, adrs_catalog_path=adrs_path
            )
            self.assertIsNone(active_err)
            self.assertEqual(active_only, ["base_opt"])

            # Add a new catalog entry with zero edits to adrs.json -> immediately selectable!
            items_path.write_text(
                json.dumps(
                    {
                        "items": [
                            {"id": "base_opt", "status": "active"},
                            {"id": "planned_opt", "status": "planned"},
                            {"id": "new_scaled_opt", "status": "active"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            resolved_new, new_err = resolve_adr_option(
                "0001",
                "dynamic_items",
                requested_option_id="new_scaled_opt",
                base_dir=root,
                adrs_catalog_path=adrs_path,
            )
            self.assertIsNone(new_err)
            assert resolved_new is not None
            self.assertEqual(resolved_new["id"], "new_scaled_opt")

            # Verify mode guardrails directly.
            _, dup_errors = resolve_adr_selectable_options(
                {
                    "collection_key": "items",
                    "option_id_field": "id",
                    "option_resolution_mode": "catalog_all",
                    "selectable_option_ids": ["base_opt"],
                },
                {"items": [{"id": "base_opt", "status": "active"}]},
            )
            self.assertTrue(any("omits hardcoded" in msg for msg in dup_errors))

            all_opts, all_errs = resolve_adr_selectable_options(
                {
                    "collection_key": "items",
                    "option_id_field": "id",
                    "option_resolution_mode": "catalog_all",
                    "excluded_option_ids": ["planned_opt"],
                },
                {
                    "items": [
                        {"id": "base_opt", "status": "active"},
                        {"id": "planned_opt", "status": "planned"},
                    ]
                },
            )
            self.assertEqual(all_errs, [])
            self.assertEqual(all_opts, ["base_opt"])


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
        self.assertEqual(len(registry), 25)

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
        self.assertTrue({"tools.json", "gates.json"}.issubset(oversized_files))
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
        models_data = json.loads(Path("catalogs/models.json").read_text(encoding="utf-8"))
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
                "entry_id": "local_gpu_default",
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
        skills = json.loads(Path("catalogs/skills.json").read_text(encoding="utf-8"))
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
        py_files = sorted(Path("src").rglob("*.py")) + sorted(Path("adapters").rglob("*.py"))
        self.assertEqual(complexity_cap_check(py_files, max_complexity=10), [])
        self.assertEqual(static_security_scan(py_files), [])
        self.assertFalse(check_catalog_integrity())
        self.assertFalse(run_gates_from_catalog())


if __name__ == "__main__":
    unittest.main()
