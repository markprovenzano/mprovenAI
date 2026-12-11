"""Unit tests validating the forward Roadmap catalog and archived Completed Roadmap catalog."""

import json
import unittest
from pathlib import Path

from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.run_gates import check_catalog_integrity
from mprovenAI.harness.validate import load_schema, validate_payload

ROADMAP_CATALOG_PATH = Path("catalogs/roadmap.json")
ROADMAP_SCHEMA_PATH = Path("catalogs/schemas/roadmap.json")
ROADMAP_COMPLETED_CATALOG_PATH = Path("catalogs/roadmap_completed.json")
ROADMAP_COMPLETED_SCHEMA_PATH = Path("catalogs/schemas/roadmap_completed.json")
MODELS_CATALOG_PATH = Path("catalogs/models.json")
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

    def test_forward_roadmap_stays_lean_and_defers_db_normalization_slice(self) -> None:
        """Forward roadmap ranks planned Slice 5.9 ahead of deferred Slices 5.10 and 5.11."""
        roadmap = json.loads(ROADMAP_CATALOG_PATH.read_text(encoding="utf-8"))
        self.assertIn("prioritization_policy", roadmap)
        slices = roadmap["slices"]
        slice_ids = [entry["slice_id"] for entry in slices]
        self.assertEqual(slice_ids, ["5.9", "5.10", "5.11"])

        by_id = {entry["slice_id"]: entry for entry in slices}
        self.assertEqual(by_id["5.9"]["status"], "planned")
        self.assertEqual(by_id["5.10"]["status"], "deferred")
        self.assertEqual(by_id["5.11"]["status"], "deferred")

        for entry in slices:
            self.assertNotEqual(entry["status"], "completed")
            self.assertIn("priority_signals", entry)
            self.assertTrue(entry["deliverables"], entry["slice_id"])
            self.assertTrue(entry["exit_criteria"], entry["slice_id"])
            self.assertTrue(entry["catalog_impacts"], entry["slice_id"])
            self.assertTrue(entry["adaptation_hooks"], entry["slice_id"])

        # Slice 5.10 captures normalization principles and evaluates SQLite, PostgreSQL, DuckDB.
        db_slice_text = json.dumps(by_id["5.10"])
        for token in ("normalization", "SQLite", "PostgreSQL", "DuckDB", "RL"):
            self.assertIn(token, db_slice_text)
        self.assertIs(by_id["5.10"]["adr_required"], True)
        self.assertEqual(by_id["5.10"]["priority_signals"]["priority_tier"], "deferred")

    def test_completed_roadmap_archive_records_slices_5_1_through_5_8_10_and_gates(self) -> None:
        """Completed archive records Slices 5.1-5.8.10 with PR provenance and valid model slots."""
        completed = json.loads(ROADMAP_COMPLETED_CATALOG_PATH.read_text(encoding="utf-8"))
        entries = completed["completed_slices"]
        slice_ids = [entry["slice_id"] for entry in entries]
        self.assertEqual(
            slice_ids,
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

        by_id = {entry["slice_id"]: entry for entry in entries}
        expected_prs = {
            "5.1": "#57",
            "5.2": "#58",
            "5.3": "#59",
            "5.4": "#60",
            "5.5": "#61",
            "5.6": "#62",
            "5.7": "#63",
            "5.8": "#64",
            "5.8.1": "#65",
            "5.8.2": "#66",
            "5.8.3": "#67",
            "5.8.4": "#68",
            "5.8.5": "#69",
            "5.8.6": "#70",
            "5.8.7": "#71",
            "5.8.8": "#72",
            "5.8.9": "#73",
            "5.8.10": "#74",
        }
        for sid, pr_ref in expected_prs.items():
            self.assertEqual(by_id[sid]["status"], "completed")
            self.assertEqual(by_id[sid]["pr_ref"], pr_ref)
            self.assertTrue(by_id[sid]["deliverables"], sid)
            self.assertTrue(by_id[sid]["exit_criteria"], sid)
            self.assertTrue(by_id[sid]["catalog_impacts"], sid)
            self.assertTrue(by_id[sid]["adaptation_hooks"], sid)

        self.assertEqual(
            by_id["5.8"]["merged_commit"],
            "2ec69f3b642dc0d439673a75905d461327fc3724",
        )
        self.assertEqual(
            by_id["5.8.1"]["merged_commit"],
            "3b13e252774e1e51122067a7abeca5f16a62c3c5",
        )
        self.assertEqual(
            by_id["5.8.2"]["merged_commit"],
            "06fb49269c2a957c24f04a2faedc8b99e75824c6",
        )
        self.assertEqual(
            by_id["5.8.3"]["merged_commit"],
            "cb8220193ede94375df2de9a481e4a09b6267b96",
        )
        self.assertEqual(
            by_id["5.8.4"]["merged_commit"],
            "c60c1211c0b9b7c38097e12b7e6d5fcb660abe98",
        )
        self.assertEqual(
            by_id["5.8.5"]["merged_commit"],
            "86d40cef970048b52038b383e3a9b17991b21c7f",
        )
        self.assertEqual(
            by_id["5.8.6"]["merged_commit"],
            "87a304bf102214224fde21c5536c2fd4188bd8a5",
        )
        self.assertEqual(
            by_id["5.8.7"]["merged_commit"],
            "c352b323522ed42f85a9558a0a4bdc871d5f6ed1",
        )
        self.assertEqual(
            by_id["5.8.8"]["merged_commit"],
            "5b5f4735a0ff8ae9083ab8a8372dbe91ec7556f7",
        )
        self.assertEqual(
            by_id["5.8.9"]["merged_commit"],
            "933c7c1ecf711cc60a28142c05805008913a4e82",
        )
        self.assertEqual(
            by_id["5.8.10"]["merged_commit"],
            "48d5c75832f79773f017005e5772236e80d49334",
        )
        for pre_live_id in ("5.1", "5.2", "5.3", "5.4", "5.5"):
            self.assertIs(by_id[pre_live_id]["live_models_active"], False)
        self.assertIs(by_id["5.5"]["adr_required"], True)
        self.assertIs(by_id["5.6"]["live_models_active"], True)

        models_data = json.loads(MODELS_CATALOG_PATH.read_text(encoding="utf-8"))
        model_ids = {entry["model_id"] for entry in models_data["models"]}
        for slot in by_id["5.6"]["target_model_slots"]:
            self.assertIn(slot, model_ids)

        gates_data = json.loads(GATES_CATALOG_PATH.read_text(encoding="utf-8"))
        gates_by_id = {entry["check_id"]: entry for entry in gates_data["gates"]}
        self.assertEqual(gates_by_id["dev_preflight_check"]["status"], "active")
        self.assertIs(gates_by_id["dev_preflight_check"]["blocking"], False)
        self.assertEqual(gates_by_id["runtime_secret_redaction_gate"]["status"], "active")
        self.assertIs(gates_by_id["runtime_secret_redaction_gate"]["blocking"], True)
        self.assertEqual(gates_by_id["model_activation_gate"]["status"], "active")
        self.assertIs(gates_by_id["model_activation_gate"]["blocking"], True)
        self.assertEqual(gates_by_id["roadmap_archiving_gate"]["status"], "active")
        self.assertIs(gates_by_id["roadmap_archiving_gate"]["blocking"], True)
        self.assertEqual(gates_by_id["catalog_normalization_gate"]["status"], "active")
        self.assertIs(gates_by_id["catalog_normalization_gate"]["blocking"], True)


if __name__ == "__main__":
    unittest.main()
