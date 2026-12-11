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

_OMIT_MERGED_COMMIT = object()


def _sample_slice(
    slice_id: str,
    *,
    status: str = "planned",
    pr_ref: str | None = None,
    dependencies: list[str] | None = None,
    merged_commit: Any = _OMIT_MERGED_COMMIT,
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
    if merged_commit is not _OMIT_MERGED_COMMIT:
        entry["merged_commit"] = merged_commit
    return entry


def _archive_errors(active_doc: dict[str, Any], completed_doc: dict[str, Any]) -> list[str]:
    """Validate two synthetic roadmap documents against the live Draft 2020-12 schemas."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        root = Path(tmp_dir)
        active_path = root / "roadmap.json"
        completed_path = root / "roadmap_completed.json"
        active_path.write_text(json.dumps(active_doc), encoding="utf-8")
        completed_path.write_text(json.dumps(completed_doc), encoding="utf-8")
        return validate_roadmap_archiving(
            Path("."),
            roadmap_path=active_path,
            completed_roadmap_path=completed_path,
            roadmap_schema_path=ROADMAP_SCHEMA_PATH,
            completed_schema_path=ROADMAP_COMPLETED_SCHEMA_PATH,
        )


def _unused_slice_id(known: set[str]) -> str:
    """Return a slice id absent from the supplied live or synthetic id set."""
    candidate = 90
    while f"9.{candidate}" in known:
        candidate += 1
    return f"9.{candidate}"


class TestRoadmapArchivingGate(unittest.TestCase):
    """Verify deterministic active-vs-completed roadmap separation and provenance enforcement."""

    def test_live_repository_roadmap_archiving_passes_structural_invariants(self) -> None:
        """Live stores pass the gate with unique ids, separation, and provenance shape."""
        gates, gate_errors = load_gates_catalog()
        self.assertEqual(gate_errors, [])
        archive_gate = next(
            gate for gate in gates if gate.get("check_id") == "roadmap_archiving_gate"
        )
        policy = archive_gate["archive_policy"]
        self.assertNotIn("required_completed_entries", policy)
        self.assertEqual(policy["active_catalog_path"], "catalogs/roadmap.json")
        self.assertEqual(policy["completed_catalog_path"], "catalogs/roadmap_completed.json")
        self.assertEqual(policy["completed_status_value"], "completed")

        self.assertEqual(validate_roadmap_archiving(Path("."), archive_policy=policy), [])

        active, completed, load_errors = load_roadmap_slices(Path("."))
        self.assertEqual(load_errors, [])
        self.assertTrue(active)
        self.assertTrue(completed)
        active_ids = [item["slice_id"] for item in active]
        completed_ids = [item["slice_id"] for item in completed]
        self.assertEqual(len(active_ids), len(set(active_ids)))
        self.assertEqual(len(completed_ids), len(set(completed_ids)))
        self.assertTrue(set(active_ids).isdisjoint(completed_ids))
        self.assertTrue(all(item["status"] != "completed" for item in active))
        self.assertTrue(all(item["status"] == "completed" for item in completed))
        for item in completed:
            self.assertRegex(str(item["pr_ref"]), r"^#\d+$")

    def test_synthetic_archive_passes_when_stores_stay_separated(self) -> None:
        """A temporary pair of catalogs with valid provenance passes the archiving gate."""
        errors = _archive_errors(
            {
                "slices": [
                    _sample_slice("9.2", status="planned", dependencies=["9.1"]),
                    _sample_slice("9.3", status="deferred"),
                ]
            },
            {
                "completed_slices": [
                    _sample_slice("9.1", status="completed", pr_ref="#11", merged_commit="abc1234"),
                    _sample_slice("9.0", status="completed", pr_ref="#10", merged_commit=None),
                ]
            },
        )
        self.assertEqual(errors, [])

    def test_synthetic_archive_blocks_status_overlap_dependencies_and_provenance(self) -> None:
        """Structural violations on temporary catalogs fail closed without a fixed slice list."""
        overlap = _archive_errors(
            {
                "slices": [
                    _sample_slice("9.1", status="completed", pr_ref="#1"),
                    _sample_slice("9.2", status="planned", dependencies=["9.99"]),
                    _sample_slice("9.4", status="planned", dependencies=["9.4"]),
                    _sample_slice("9.2", status="planned"),
                ]
            },
            {
                "completed_slices": [
                    _sample_slice("9.1", status="completed", pr_ref="#1"),
                    _sample_slice("9.0", status="planned", pr_ref=None),
                    _sample_slice("9.0", status="completed", pr_ref="12"),
                ]
            },
        )
        joined = " | ".join(overlap)
        self.assertIn("completed slice belongs in completed-roadmap archive", joined)
        self.assertIn("duplicate slice_id '9.1'", joined)
        self.assertIn("duplicate slice_id '9.2'", joined)
        self.assertIn("duplicate slice_id '9.0'", joined)
        self.assertIn("archived entry status 'planned'", joined)
        self.assertIn("pr_ref must match '#<digits>'", joined)
        self.assertIn("dependency '9.99' absent", joined)
        self.assertIn("self-dependency", joined)

        bad_commit = _archive_errors(
            {"slices": [_sample_slice("9.2", status="planned", dependencies=["9.1"])]},
            {
                "completed_slices": [
                    _sample_slice("9.1", status="completed", pr_ref="#11", merged_commit="notasha")
                ]
            },
        )
        self.assertTrue(
            any("merged_commit must be a hexadecimal SHA" in err for err in bad_commit),
            bad_commit,
        )
        self.assertFalse(any("schema errors=" in err for err in bad_commit), bad_commit)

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
        active, completed, load_errors = load_roadmap_slices(Path("."))
        self.assertEqual(load_errors, [])
        self.assertTrue(active)
        self.assertTrue(completed)
        known = {item["slice_id"] for item in active} | {item["slice_id"] for item in completed}
        fresh_id = _unused_slice_id(known)
        archived_id = completed[0]["slice_id"]
        forward_id = active[0]["slice_id"]

        # Clean planned slice for roadmap.json validates cleanly.
        clean_forward = validate_catalog_entry_onboarding(
            {
                "target_catalog": "roadmap.json",
                "entry_id": fresh_id,
                "target_status": "planned",
                "entry_payload": _sample_slice(fresh_id, status="planned"),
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
                "entry_id": fresh_id,
                "target_status": "completed",
                "entry_payload": _sample_slice(fresh_id, status="completed", pr_ref="#99"),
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
                "entry_id": archived_id,
                "target_status": "planned",
                "entry_payload": _sample_slice(archived_id, status="planned"),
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
                "entry_id": fresh_id,
                "target_status": "completed",
                "entry_payload": _sample_slice(fresh_id, status="completed", pr_ref="#100"),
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
                "entry_id": forward_id,
                "target_status": "planned",
                "entry_payload": _sample_slice(forward_id, status="planned"),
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
