"""Dedicated unit tests for roadmap archiving, slim forward focus, and cross-store gates."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import (
    ROADMAP_CATALOG_PATH,
    ROADMAP_COMPLETED_CATALOG_PATH,
    ROADMAP_COMPLETED_SCHEMA_PATH,
    ROADMAP_SCHEMA_PATH,
    audit_catalog_hygiene,
    load_catalog_registry,
    load_roadmap_slices,
    validate_catalog_curation_action,
    validate_catalog_entry_onboarding,
    validate_roadmap_archiving,
)
from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    evaluate_adr_revisit_triggers,
    module_boundary_check,
    static_security_scan,
)
from mprovenAI.harness.run_gates import (
    check_catalog_integrity,
    load_gates_catalog,
    run_gates_from_catalog,
)


def _sample_slice(
    slice_id: str,
    *,
    status: str = "planned",
    pr_ref: str | None = None,
    dependencies: list[str] | None = None,
) -> dict[str, Any]:
    """Build a schema-valid roadmap slice entry for isolated archiving tests."""
    entry: dict[str, Any] = {
        "slice_id": slice_id,
        "milestone": 5,
        "title": f"Sample Slice {slice_id}",
        "status": status,
        "branch_name": f"feat/sample-{slice_id.replace('.', '-')}",
        "pr_ref": pr_ref,
        "objective": "Deliver verifiable modular roadmap progress.",
        "deliverables": ["Validated schema and deterministic test coverage."],
        "dependencies": list(dependencies or []),
        "exit_criteria": ["All deterministic gates pass."],
        "catalog_impacts": ["catalogs/roadmap.json"],
        "adaptation_hooks": ["Refine catalog parameters from telemetry."],
        "adr_required": False,
        "live_models_active": False,
    }
    return entry


class TestRoadmapArchivingGate(unittest.TestCase):
    """Verify deterministic active-vs-completed roadmap separation and provenance enforcement."""

    def test_live_repository_roadmap_archiving_passes_with_declarative_gate_policy(self) -> None:
        """Live roadmap.json and roadmap_completed.json satisfy roadmap_archiving_gate policy."""
        gates, gate_errors = load_gates_catalog()
        self.assertEqual(gate_errors, [])
        archive_gate = next(
            gate for gate in gates if gate.get("check_id") == "roadmap_archiving_gate"
        )
        policy = archive_gate["archive_policy"]
        self.assertEqual(
            policy["required_completed_entries"],
            [
                {"entry_id": "5.8", "pr_ref": "#64"},
                {"entry_id": "5.8.1", "pr_ref": "#65"},
                {"entry_id": "5.8.2", "pr_ref": "#66"},
                {"entry_id": "5.8.3", "pr_ref": "#67"},
                {"entry_id": "5.8.4", "pr_ref": "#68"},
                {"entry_id": "5.8.5", "pr_ref": "#69"},
                {"entry_id": "5.8.6", "pr_ref": "#70"},
                {"entry_id": "5.8.7", "pr_ref": "#71"},
                {"entry_id": "5.8.8", "pr_ref": "#72"},
                {"entry_id": "5.8.9", "pr_ref": "#73"},
                {"entry_id": "5.8.10", "pr_ref": "#74"},
            ],
        )

        self.assertEqual(validate_roadmap_archiving(Path("."), archive_policy=policy), [])

        active, completed, load_errors = load_roadmap_slices(Path("."))
        self.assertEqual(load_errors, [])
        self.assertEqual(
            [item["slice_id"] for item in active],
            ["5.9", "5.10", "5.11"],
        )
        self.assertEqual(
            [item["slice_id"] for item in completed],
            [
                "5.1",
                "5.2",
                "5.3",
                "5.4",
                "5.5",
                "5.6",
                "5.7",
                "5.8",
                "5.8.1",
                "5.8.2",
                "5.8.3",
                "5.8.4",
                "5.8.5",
                "5.8.6",
                "5.8.7",
                "5.8.8",
                "5.8.9",
                "5.8.10",
            ],
        )

    def test_validate_roadmap_archiving_blocks_completed_in_forward_and_duplicates(self) -> None:
        """Completed slices in forward store, duplicates, missing deps, and wrong PR ref fail."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            active_path = root / "roadmap.json"
            completed_path = root / "roadmap_completed.json"

            # 1. Completed slice placed in forward roadmap + duplicate ID across stores.
            active_path.write_text(
                json.dumps(
                    {
                        "slices": [
                            _sample_slice("5.8", status="completed", pr_ref="#64"),
                            _sample_slice("5.9", status="planned", dependencies=["5.99"]),
                            _sample_slice("5.10", status="planned", dependencies=["5.10"]),
                        ]
                    }
                ),
                encoding="utf-8",
            )
            completed_path.write_text(
                json.dumps(
                    {
                        "completed_slices": [
                            _sample_slice("5.8", status="completed", pr_ref="#64"),
                            _sample_slice("5.7", status="planned", pr_ref=None),
                        ]
                    }
                ),
                encoding="utf-8",
            )

            errors = validate_roadmap_archiving(
                Path("."),
                roadmap_path=active_path,
                completed_roadmap_path=completed_path,
                roadmap_schema_path=ROADMAP_SCHEMA_PATH,
                completed_schema_path=ROADMAP_COMPLETED_SCHEMA_PATH,
                required_completed_entries=[{"entry_id": "5.8", "pr_ref": "#65"}],
            )
            joined = " | ".join(errors)
            self.assertIn("completed slice belongs in completed-roadmap archive", joined)
            self.assertIn("duplicate slice_id '5.8'", joined)
            self.assertIn("archived entry status 'planned'", joined)
            self.assertIn("requires non-blank pr_ref", joined)
            self.assertIn("dependency '5.99' absent", joined)
            self.assertIn("self-dependency", joined)
            self.assertIn("pr_ref='#65'", joined)

            # 2. Missing required completed entry blocks deterministically.
            active_path.write_text(
                json.dumps({"slices": [_sample_slice("5.9", status="planned")]}),
                encoding="utf-8",
            )
            completed_path.write_text(
                json.dumps({"completed_slices": []}),
                encoding="utf-8",
            )
            missing_errs = validate_roadmap_archiving(
                Path("."),
                roadmap_path=active_path,
                completed_roadmap_path=completed_path,
                roadmap_schema_path=ROADMAP_SCHEMA_PATH,
                completed_schema_path=ROADMAP_COMPLETED_SCHEMA_PATH,
                required_completed_entries=[{"entry_id": "5.8", "pr_ref": "#64"}],
            )
            self.assertTrue(
                any("required completed slice '5.8'" in err for err in missing_errs),
                missing_errs,
            )

    def test_load_roadmap_slices_fails_closed_on_missing_or_invalid_files(self) -> None:
        """Missing files or malformed collection keys return structured loader errors."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            bad_active = root / "roadmap.json"
            bad_completed = root / "roadmap_completed.json"
            bad_active.write_text(json.dumps({"slices": "not-a-list"}), encoding="utf-8")
            bad_completed.write_text(json.dumps({"completed_slices": {}}), encoding="utf-8")
            active, completed, errs = load_roadmap_slices(
                root,
                roadmap_path=bad_active,
                completed_roadmap_path=bad_completed,
            )
            self.assertEqual(active, [])
            self.assertEqual(completed, [])
            self.assertEqual(len(errs), 2)

            _, _, missing_errs = load_roadmap_slices(
                root,
                roadmap_path=root / "absent.json",
                completed_roadmap_path=root / "absent_completed.json",
            )
            self.assertEqual(len(missing_errs), 2)


class TestRoadmapOnboardingRetentionAndAdrSync(unittest.TestCase):
    """Verify catalog registry, onboarding guards, retention protection, and ADR triggers."""

    def test_meta_registry_hygiene_and_retention_protection_cover_roadmap_archive(self) -> None:
        """roadmap_completed.json is registered and retention-protected; roadmap.json is slim."""
        registry, protected_classes, reg_errors = load_catalog_registry()
        self.assertEqual(reg_errors, [])
        self.assertEqual(protected_classes, {"protected_core", "long_term_foundation"})
        self.assertIn("roadmap_completed.json", registry)
        self.assertEqual(
            registry["roadmap_completed.json"]["retention_class"], "long_term_foundation"
        )
        self.assertIs(registry["roadmap_completed.json"]["allow_retirement"], False)
        self.assertEqual(registry["roadmap.json"]["onboarding_status"], "active")

        report = audit_catalog_hygiene(Path("."))
        self.assertEqual(report["errors"], [])
        self.assertIn("roadmap_completed.json", report["protected_catalogs"])
        oversized_files = {item["catalog_file"] for item in report["oversized_catalogs"]}
        self.assertNotIn("roadmap.json", oversized_files)
        self.assertNotIn("roadmap_completed.json", oversized_files)

        # Retention protection blocks retiring roadmap_completed.json.
        retire_archive = validate_catalog_curation_action(
            {"catalog_file": "roadmap_completed.json", "action": "retire"}
        )
        self.assertEqual(retire_archive["status"], "blocked")
        self.assertIs(retire_archive["retention_protected"], True)

        # Archiving curation action remains allowed on roadmap.json.
        archive_action = validate_catalog_curation_action(
            {"catalog_file": "roadmap.json", "action": "archive_completed"}
        )
        self.assertEqual(archive_action["status"], "allowed")

    def test_entry_onboarding_enforces_active_vs_completed_roadmap_placement(self) -> None:
        """Entry onboarding accepts clean slices and blocks misplaced or cross-store duplicates."""
        # Clean planned slice for roadmap.json validates cleanly.
        clean_forward = validate_catalog_entry_onboarding(
            {
                "target_catalog": "roadmap.json",
                "entry_id": "5.20",
                "target_status": "planned",
                "entry_payload": _sample_slice("5.20", status="planned", dependencies=["5.10"]),
                "provenance": {"submitted_by": "developer", "source": "manual_pr"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            }
        )
        self.assertEqual(clean_forward["status"], "validated", clean_forward["errors"])

        # Completed slice targeting forward roadmap.json blocks.
        completed_into_forward = validate_catalog_entry_onboarding(
            {
                "target_catalog": "roadmap.json",
                "entry_id": "5.20",
                "target_status": "completed",
                "entry_payload": _sample_slice("5.20", status="completed", pr_ref="#99"),
                "provenance": {"submitted_by": "developer", "source": "manual_pr"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            }
        )
        self.assertEqual(completed_into_forward["status"], "blocked")
        self.assertTrue(
            any("roadmap_completed.json" in err for err in completed_into_forward["errors"]),
            completed_into_forward["errors"],
        )

        # Duplicate slice_id already archived in roadmap_completed.json blocks in roadmap.json.
        dup_archived_in_forward = validate_catalog_entry_onboarding(
            {
                "target_catalog": "roadmap.json",
                "entry_id": "5.8",
                "target_status": "planned",
                "entry_payload": _sample_slice("5.8", status="planned"),
                "provenance": {"submitted_by": "developer", "source": "manual_pr"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            }
        )
        self.assertEqual(dup_archived_in_forward["status"], "blocked")
        self.assertTrue(
            any("duplicate slice_id" in err for err in dup_archived_in_forward["errors"]),
            dup_archived_in_forward["errors"],
        )

        # Clean completed slice for roadmap_completed.json validates cleanly.
        clean_archived = validate_catalog_entry_onboarding(
            {
                "target_catalog": "roadmap_completed.json",
                "entry_id": "5.12",
                "target_status": "completed",
                "entry_payload": _sample_slice("5.12", status="completed", pr_ref="#100"),
                "provenance": {"submitted_by": "developer", "source": "manual_pr"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            }
        )
        self.assertEqual(clean_archived["status"], "validated", clean_archived["errors"])

        # Planned slice targeting roadmap_completed.json and duplicate active ID both block.
        planned_into_archive = validate_catalog_entry_onboarding(
            {
                "target_catalog": "roadmap_completed.json",
                "entry_id": "5.9",
                "target_status": "planned",
                "entry_payload": _sample_slice("5.9", status="planned"),
                "provenance": {"submitted_by": "developer", "source": "manual_pr"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            }
        )
        self.assertEqual(planned_into_archive["status"], "blocked")
        joined = " | ".join(planned_into_archive["errors"])
        self.assertIn("status='completed'", joined)
        self.assertIn("duplicate slice_id", joined)

    def test_adr_revisit_triggers_read_completed_roadmap_archive(self) -> None:
        """evaluate_adr_revisit_triggers resolves Slice 5.8 status from roadmap_completed.json."""
        due_live = evaluate_adr_revisit_triggers(Path("."))
        self.assertEqual([item["adr_id"] for item in due_live], ["0001", "0002", "0003"])
        for item in due_live:
            self.assertTrue(
                any("slice_5_8_completed" in trig for trig in item["matched_triggers"]),
                item,
            )

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            active_tmp = root / "roadmap.json"
            completed_tmp = root / "roadmap_completed.json"
            active_tmp.write_text(
                json.dumps({"slices": [_sample_slice("5.8", status="in_progress")]}),
                encoding="utf-8",
            )
            completed_tmp.write_text(
                json.dumps(
                    {"completed_slices": [_sample_slice("5.7", status="completed", pr_ref="#63")]}
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                evaluate_adr_revisit_triggers(
                    Path("."),
                    roadmap_catalog_path=active_tmp,
                    completed_roadmap_path=completed_tmp,
                ),
                [],
            )

            # Moving Slice 5.8 into completed archive activates all three ADR revisit triggers.
            active_tmp.write_text(
                json.dumps({"slices": [_sample_slice("5.9", status="planned")]}),
                encoding="utf-8",
            )
            completed_tmp.write_text(
                json.dumps(
                    {
                        "completed_slices": [
                            _sample_slice("5.8", status="completed", pr_ref="#64"),
                        ]
                    }
                ),
                encoding="utf-8",
            )
            due_archived = evaluate_adr_revisit_triggers(
                Path("."),
                roadmap_catalog_path=active_tmp,
                completed_roadmap_path=completed_tmp,
            )
            self.assertEqual([item["adr_id"] for item in due_archived], ["0001", "0002", "0003"])

    def test_boundaries_complexity_and_all_active_gates_pass(self) -> None:
        """Projection purity, adapter isolation, complexity cap, security scan, and gates pass."""
        self.assertTrue(ROADMAP_CATALOG_PATH.is_file())
        self.assertTrue(ROADMAP_COMPLETED_CATALOG_PATH.is_file())
        self.assertEqual(module_boundary_check(Path(".")), [])
        py_files = sorted(Path("src").rglob("*.py")) + sorted(Path("adapters").rglob("*.py"))
        self.assertEqual(complexity_cap_check(py_files, max_complexity=10), [])
        self.assertEqual(static_security_scan(py_files), [])
        self.assertFalse(check_catalog_integrity())
        self.assertFalse(run_gates_from_catalog())


if __name__ == "__main__":
    unittest.main()
