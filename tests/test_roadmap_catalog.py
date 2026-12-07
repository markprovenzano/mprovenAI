"""Unit tests validating the modular Milestone 5 Roadmap catalog and slice invariants."""

import json
import unittest
from pathlib import Path

from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.run_gates import check_catalog_integrity
from mprovenAI.harness.validate import load_schema, validate_payload

ROADMAP_CATALOG_PATH = Path("catalogs/roadmap.json")
ROADMAP_SCHEMA_PATH = Path("catalogs/schemas/roadmap.json")
MODELS_CATALOG_PATH = Path("catalogs/models.json")
GATES_CATALOG_PATH = Path("catalogs/gates.json")


class TestMilestone5RoadmapCatalog(unittest.TestCase):
    """Verify catalogs/roadmap.json structure, framing, slice order, and model gating."""

    def test_roadmap_catalog_validates_strictly_and_uses_positive_framing(self) -> None:
        """Roadmap catalog and schema enforce Draft 2020-12, positive framing, and purity."""
        schema_text = ROADMAP_SCHEMA_PATH.read_text(encoding="utf-8")
        catalog_text = ROADMAP_CATALOG_PATH.read_text(encoding="utf-8")

        self.assertEqual(negative_framing_detector(schema_text), [])
        self.assertEqual(stateful_drift_detector(schema_text), [])
        self.assertEqual(negative_framing_detector(catalog_text), [])
        self.assertEqual(stateful_drift_detector(catalog_text), [])

        schema = load_schema(ROADMAP_SCHEMA_PATH)
        catalog = json.loads(catalog_text)
        self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
        self.assertIs(schema["additionalProperties"], False)
        self.assertEqual(validate_payload(catalog, schema), [])
        self.assertTrue(validate_payload({**catalog, "extra": True}, schema))
        self.assertFalse(check_catalog_integrity())

    def test_milestone5_slices_are_modular_ordered_and_reference_catalog_slots(self) -> None:
        """Milestone 5 slices 5.1-5.9 declare adaptation hooks, valid model slots, and gating."""
        roadmap = json.loads(ROADMAP_CATALOG_PATH.read_text(encoding="utf-8"))
        slices = roadmap["slices"]
        slice_ids = [entry["slice_id"] for entry in slices]
        self.assertEqual(slice_ids, ["5.1", "5.2", "5.3", "5.4", "5.5", "5.6", "5.7", "5.8", "5.9"])

        by_id = {entry["slice_id"]: entry for entry in slices}
        self.assertEqual(by_id["5.1"]["status"], "completed")
        self.assertEqual(by_id["5.1"]["pr_ref"], "#57")
        self.assertEqual(by_id["5.2"]["status"], "completed")
        self.assertEqual(by_id["5.2"]["pr_ref"], "#58")
        self.assertEqual(by_id["5.3"]["status"], "completed")
        self.assertEqual(by_id["5.3"]["pr_ref"], "#59")
        self.assertEqual(by_id["5.4"]["status"], "completed")
        self.assertEqual(by_id["5.4"]["pr_ref"], "#60")
        self.assertEqual(by_id["5.5"]["status"], "completed")
        self.assertEqual(by_id["5.5"]["pr_ref"], "#61")
        self.assertEqual(by_id["5.6"]["status"], "completed")
        self.assertEqual(by_id["5.6"]["pr_ref"], "#62")
        self.assertEqual(by_id["5.7"]["status"], "completed")
        self.assertEqual(by_id["5.7"]["pr_ref"], "#63")
        self.assertEqual(by_id["5.8"]["status"], "in_progress")
        self.assertEqual(by_id["5.9"]["status"], "planned")

        for entry in slices:
            self.assertTrue(entry["deliverables"], entry["slice_id"])
            self.assertTrue(entry["exit_criteria"], entry["slice_id"])
            self.assertTrue(entry["catalog_impacts"], entry["slice_id"])
            self.assertTrue(entry["adaptation_hooks"], entry["slice_id"])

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


if __name__ == "__main__":
    unittest.main()
