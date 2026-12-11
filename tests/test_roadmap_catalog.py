"""Unit tests validating the forward Roadmap catalog and archived Completed Roadmap catalog."""

import json
import re
import unittest
from pathlib import Path

from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.run_gates import check_catalog_integrity
from mprovenAI.harness.runtime_policy import validate_roadmap_slice_contracts
from mprovenAI.harness.validate import load_schema, validate_payload

_SLUG_ID = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
_LEGACY_SLICE_ID = re.compile(r"^\d+(?:\.\d+)+$")
_SLICE_REF = re.compile(r"^(?:[a-z][a-z0-9]*(?:-[a-z0-9]+)*|\d+(?:\.\d+)+)$")

ROADMAP_CATALOG_PATH = Path("catalogs/roadmap.json")
ROADMAP_SCHEMA_PATH = Path("catalogs/schemas/roadmap.json")
ROADMAP_COMPLETED_CATALOG_PATH = Path("catalogs/roadmap_completed.json")
ROADMAP_COMPLETED_SCHEMA_PATH = Path("catalogs/schemas/roadmap_completed.json")
GATES_CATALOG_PATH = Path("catalogs/gates.json")


class TestMilestone5RoadmapCatalog(unittest.TestCase):
    """Verify forward roadmap.json and archived roadmap_completed.json structure and framing."""

    def test_roadmap_catalogs_validate_strictly_and_use_positive_framing(self) -> None:
        """Forward and completed roadmap catalogs and schemas enforce Draft 2020-12 and framing."""
        for catalog_path, schema_path in (
            (ROADMAP_CATALOG_PATH, ROADMAP_SCHEMA_PATH),
            (ROADMAP_COMPLETED_CATALOG_PATH, ROADMAP_COMPLETED_SCHEMA_PATH),
        ):
            schema_text = schema_path.read_text(encoding="utf-8")
            catalog_text = catalog_path.read_text(encoding="utf-8")

            self.assertEqual(negative_framing_detector(schema_text), [], str(schema_path))
            self.assertEqual(stateful_drift_detector(schema_text), [], str(schema_path))
            self.assertEqual(negative_framing_detector(catalog_text), [], str(catalog_path))
            self.assertEqual(stateful_drift_detector(catalog_text), [], str(catalog_path))

            schema = load_schema(schema_path)
            catalog = json.loads(catalog_text)
            self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
            self.assertIs(schema["additionalProperties"], False)
            self.assertEqual(validate_payload(catalog, schema), [], str(catalog_path))
            self.assertTrue(validate_payload({**catalog, "extra": True}, schema))

        self.assertFalse(check_catalog_integrity())

    def test_live_roadmap_stores_satisfy_structural_invariants(self) -> None:
        """Live catalogs stay non-empty, unique, separated, and provenance-valid."""
        roadmap = json.loads(ROADMAP_CATALOG_PATH.read_text(encoding="utf-8"))
        completed = json.loads(ROADMAP_COMPLETED_CATALOG_PATH.read_text(encoding="utf-8"))
        self.assertIn("prioritization_policy", roadmap)
        active = roadmap["slices"]
        archived = completed["completed_slices"]
        self.assertTrue(active)
        self.assertTrue(archived)

        active_ids = [entry["slice_id"] for entry in active]
        archived_ids = [entry["slice_id"] for entry in archived]
        self.assertEqual(len(active_ids), len(set(active_ids)))
        self.assertEqual(len(archived_ids), len(set(archived_ids)))
        self.assertTrue(set(active_ids).isdisjoint(archived_ids))

        for entry in active:
            self.assertIn(entry["status"], {"in_progress", "planned", "deferred"})
            self.assertNotEqual(entry["status"], "completed")
            self.assertTrue(entry["deliverables"], entry["slice_id"])
            self.assertTrue(entry["exit_criteria"], entry["slice_id"])
            self.assertTrue(entry["catalog_impacts"], entry["slice_id"])
            self.assertTrue(entry["adaptation_hooks"], entry["slice_id"])
            if entry["status"] == "deferred":
                self.assertEqual(entry["priority_signals"]["priority_tier"], "deferred")

        for entry in archived:
            self.assertEqual(entry["status"], "completed")
            self.assertRegex(entry["pr_ref"], r"^#\d+$")
            merged_commit = entry.get("merged_commit")
            if merged_commit is not None:
                self.assertRegex(merged_commit, r"^[0-9a-fA-F]{7,64}$")
            self.assertTrue(entry["deliverables"], entry["slice_id"])
            self.assertTrue(entry["exit_criteria"], entry["slice_id"])
            self.assertTrue(entry["catalog_impacts"], entry["slice_id"])
            self.assertTrue(entry["adaptation_hooks"], entry["slice_id"])

        gates_data = json.loads(GATES_CATALOG_PATH.read_text(encoding="utf-8"))
        gates_by_id = {entry["check_id"]: entry for entry in gates_data["gates"]}
        archive_gate = gates_by_id["roadmap_archiving_gate"]
        self.assertEqual(archive_gate["status"], "active")
        self.assertIs(archive_gate["blocking"], True)
        self.assertNotIn("required_completed_entries", archive_gate["archive_policy"])
        self.assertEqual(gates_by_id["dev_preflight_check"]["status"], "active")
        self.assertIs(gates_by_id["dev_preflight_check"]["blocking"], False)
        self.assertEqual(gates_by_id["runtime_secret_redaction_gate"]["status"], "active")
        self.assertIs(gates_by_id["runtime_secret_redaction_gate"]["blocking"], True)
        self.assertEqual(gates_by_id["model_activation_gate"]["status"], "active")
        self.assertIs(gates_by_id["model_activation_gate"]["blocking"], True)
        self.assertEqual(gates_by_id["catalog_normalization_gate"]["status"], "active")
        self.assertIs(gates_by_id["catalog_normalization_gate"]["blocking"], True)

    def test_open_work_graph_uses_slugs_epics_and_deferred_triggers(self) -> None:
        """Open slices are slug-keyed, grouped by epic, and deferred items carry triggers."""
        roadmap = json.loads(ROADMAP_CATALOG_PATH.read_text(encoding="utf-8"))
        completed = json.loads(ROADMAP_COMPLETED_CATALOG_PATH.read_text(encoding="utf-8"))
        active = roadmap["slices"]
        archived = completed["completed_slices"]
        line_count = len(ROADMAP_CATALOG_PATH.read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(line_count, 350)
        self.assertLessEqual(len(active), 12)

        known = {entry["slice_id"] for entry in active} | {entry["slice_id"] for entry in archived}
        self.assertIn("5.8.10", known)
        by_epic: dict[str, list[str]] = {}
        for entry in active:
            self.assertRegex(entry["slice_id"], _SLUG_ID)
            self.assertRegex(entry["epic"], _SLUG_ID)
            self.assertNotIn("milestone", entry)
            self.assertNotIn("branch_name", entry)
            by_epic.setdefault(entry["epic"], []).append(entry["slice_id"])
            for dep in entry["dependencies"]:
                self.assertRegex(dep, _SLICE_REF)
                self.assertIn(dep, known)
        self.assertEqual(validate_roadmap_slice_contracts(active, label="roadmap.json"), [])
        self.assertEqual(
            by_epic["adapter-modularization"],
            [
                "split-adapter-transport",
                "split-adapter-onboarding",
                "split-adapter-model-check",
                "split-adapter-secrets",
            ],
        )
        for entry in active:
            if entry["slice_id"].startswith("split-adapter-"):
                self.assertEqual(entry["dependencies"], ["5.8.10"])
                self.assertEqual(entry["target_model_slots"], ["local_cpu_fast"])

        deferred = [entry for entry in active if entry["status"] == "deferred"]
        self.assertEqual(
            [entry["slice_id"] for entry in deferred],
            [
                "storage-graduation-sqlite-postgres-duckdb",
                "offline-rl-policy-tuning",
            ],
        )
        storage, rl_slice = deferred
        self.assertIs(storage["adr_required"], True)
        storage_triggers = [
            (item["metric"], item["operator"], item["threshold"])
            for item in storage["activation_triggers"]
        ]
        self.assertEqual(
            storage_triggers,
            [
                ("catalog_total_entries", ">=", 500),
                ("grandfathered_catalog_caps", "==", 0),
            ],
        )
        rl_triggers = [
            (item["metric"], item["operator"], item["threshold"])
            for item in rl_slice["activation_triggers"]
        ]
        self.assertEqual(rl_triggers, [("verified_live_trajectories", ">=", 50)])
        self.assertIn("SQLite", storage["objective"])
        self.assertIn("PostgreSQL", storage["objective"])
        self.assertIn("DuckDB", storage["objective"])
        self.assertIn("RL", rl_slice["objective"])
        for entry in archived:
            self.assertRegex(entry["slice_id"], _LEGACY_SLICE_ID)
            self.assertEqual(
                validate_roadmap_slice_contracts([entry], label="roadmap_completed.json"),
                [],
            )


if __name__ == "__main__":
    unittest.main()
