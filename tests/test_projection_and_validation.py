"""Unit tests for Milestone 2 context projection purity and step-decision validation."""

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from harness.gates import negative_framing_detector, stateful_drift_detector
from harness.harness import load_state, run_step
from harness.run_gates import load_agnostic_contracts, projected_prompt_history_check
from harness.validate import (
    STEP_DECISION_SCHEMA_PATH,
    load_schema,
    validate_payload,
    validate_step_decision,
)
from projection import (
    LEDGER_SLICE_FIELDS,
    project_context,
    project_ledger_slice,
    render_projected_prompt,
)

COMPACT_DELTA_SCHEMA_PATH = Path("catalogs/schemas/compact_ledger_delta.json")


class TestProjection(unittest.TestCase):
    """Verify pure Ledger-to-context projection and explicit skill interfaces."""

    def test_projection_strips_raw_history_and_audit_log(self) -> None:
        """Projected slice retains whitelisted Ledger keys and omits raw history."""
        state: dict[str, Any] = {
            "phase": "INIT",
            "open_questions": ["Confirm schema"],
            "artifacts": ["ledger/schema.json"],
            "attempt_counts": {"init": 1},
            "audit_log": [{"phase_delta": "INIT", "handoff_summary": "prior"}],
            "conversation_history": ["user: hello"],
            "messages": [{"role": "user", "content": "raw turn"}],
            "transcript": "prior chat log",
            "chat_log": "raw log",
        }

        projected = project_ledger_slice(
            state,
            "init",
            include_fields=LEDGER_SLICE_FIELDS,
        )
        self.assertEqual(projected["step"], "init")
        self.assertEqual(
            set(projected["ledger_slice"].keys()),
            set(LEDGER_SLICE_FIELDS),
        )
        self.assertNotIn("audit_log", projected["ledger_slice"])
        self.assertNotIn("conversation_history", projected)

        prompt = render_projected_prompt(projected)
        self.assertIn("Step: init. Phase: INIT.", prompt)
        self.assertFalse(projected_prompt_history_check({"context": prompt}))

    def test_projection_purity_preserves_source_state(self) -> None:
        """Mutating a projected slice leaves the source Ledger untouched."""
        state: dict[str, Any] = {
            "phase": "INIT",
            "open_questions": ["Q1"],
            "artifacts": ["a.json"],
            "attempt_counts": {"init": 1},
        }

        projected = project_ledger_slice(
            state,
            "init",
            include_fields=LEDGER_SLICE_FIELDS,
        )
        projected["ledger_slice"]["open_questions"].append("mutated")
        projected["ledger_slice"]["artifacts"].append("mutated.json")
        projected["ledger_slice"]["attempt_counts"]["init"] = 99

        self.assertEqual(state["open_questions"], ["Q1"])
        self.assertEqual(state["artifacts"], ["a.json"])
        self.assertEqual(state["attempt_counts"], {"init": 1})

    def test_projection_is_deterministic_with_explicit_skill_interface(self) -> None:
        """Identical inputs yield identical prompts and route skills explicitly."""
        state = {"phase": "INIT"}
        catalog_descriptions = {
            "positive-framing": "Describe target state affirmatively",
            "compact-handoff": "Emit compact summary",
        }

        first = project_context(
            state,
            "init",
            skill_names=("positive-framing", "compact-handoff"),
            skill_loader=catalog_descriptions.__getitem__,
        )
        second = project_context(
            state,
            "init",
            skill_names=("positive-framing", "compact-handoff"),
            skill_loader=catalog_descriptions.__getitem__,
        )

        self.assertEqual(first, second)
        self.assertIn("Step: init. Phase: INIT.", first)
        self.assertIn("Skills: Describe target state affirmatively; Emit compact summary.", first)

    def test_projection_defaults_missing_phase_to_unknown(self) -> None:
        """Missing phase defaults cleanly to unknown in the minimal prompt."""
        prompt = project_context({}, "init")
        self.assertEqual(prompt, "Step: init. Phase: unknown.")


class TestValidation(unittest.TestCase):
    """Verify JSON Schema validation for step decisions and harness step 5 wiring."""

    def test_step_decision_schema_aligns_with_compact_ledger_delta(self) -> None:
        """Step decision schema uses draft/2020-12 and matches compact delta fields."""
        step_schema = load_schema(STEP_DECISION_SCHEMA_PATH)
        compact_schema = load_schema(COMPACT_DELTA_SCHEMA_PATH)

        self.assertEqual(step_schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
        self.assertIs(step_schema["additionalProperties"], False)
        for field in compact_schema["required"]:
            self.assertIn(field, step_schema["required"])
            self.assertIn(field, step_schema["properties"])

    def test_validate_step_decision_accepts_minimal_and_extended_payloads(self) -> None:
        """Valid minimal and extended step-decision payloads return zero errors."""
        minimal = {
            "phase_delta": "INIT_COMPLETE",
            "artifacts_added": [],
            "handoff_summary": "Outcome: init complete.",
        }
        extended = {
            "phase_delta": "COMPLETE",
            "artifacts_added": ["projection/project.py"],
            "handoff_summary": "Outcome: projection module validated.",
            "decision_status": "complete",
            "next_step": "finalize",
        }

        self.assertEqual(validate_step_decision(minimal), [])
        self.assertEqual(validate_step_decision(extended), [])

    def test_validate_step_decision_rejects_invalid_payloads(self) -> None:
        """Invalid structures, extra keys, bad types, enums, and blank strings fail."""
        self.assertTrue(validate_step_decision(["invalid-root"]))
        self.assertTrue(
            validate_step_decision(
                {
                    "phase_delta": "INIT_COMPLETE",
                    "artifacts_added": [],
                }
            )
        )
        self.assertTrue(
            validate_step_decision(
                {
                    "phase_delta": "INIT_COMPLETE",
                    "artifacts_added": [],
                    "handoff_summary": "ok",
                    "unexpected_key": "extra",
                }
            )
        )
        self.assertTrue(
            validate_step_decision(
                {
                    "phase_delta": "INIT_COMPLETE",
                    "artifacts_added": "wrong-type",
                    "handoff_summary": "ok",
                }
            )
        )
        self.assertTrue(
            validate_step_decision(
                {
                    "phase_delta": "INIT_COMPLETE",
                    "artifacts_added": [""],
                    "handoff_summary": "ok",
                }
            )
        )
        self.assertTrue(
            validate_step_decision(
                {
                    "phase_delta": "INIT_COMPLETE",
                    "artifacts_added": [],
                    "handoff_summary": "ok",
                    "decision_status": "unknown_status",
                }
            )
        )
        self.assertTrue(
            validate_step_decision(
                {
                    "phase_delta": "   ",
                    "artifacts_added": [],
                    "handoff_summary": "   ",
                }
            )
        )

    def test_validate_payload_checks_integer_boolean_and_object_types(self) -> None:
        """Generic payload validator handles integer, boolean, and object schemas."""
        schema: dict[str, Any] = {
            "type": "object",
            "additionalProperties": False,
            "required": ["count", "ready", "meta"],
            "properties": {
                "count": {"type": "integer"},
                "ready": {"type": "boolean"},
                "meta": {"type": "object"},
            },
        }

        self.assertEqual(
            validate_payload({"count": 2, "ready": True, "meta": {"ok": 1}}, schema),
            [],
        )
        self.assertTrue(
            validate_payload({"count": True, "ready": True, "meta": {}}, schema),
        )
        self.assertTrue(
            validate_payload({"count": 2, "ready": "yes", "meta": []}, schema),
        )

    def test_harness_step5_blocks_schema_invalid_delta_and_preserves_ledger(self) -> None:
        """Schema-invalid deltas block at step 5 and keep the disk Ledger intact."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = Path(tmp_dir) / "current.json"
            first = run_step(ledger_path=ledger)
            self.assertEqual(first["status"], "committed")

            extra_field_delta = {
                "phase_delta": "COMPLETE",
                "artifacts_added": [],
                "handoff_summary": "Valid text.",
                "extra_field": "rejected",
            }
            with patch("harness.harness.init_handler", return_value=extra_field_delta):
                blocked_extra = run_step(ledger_path=ledger)
            self.assertEqual(blocked_extra["status"], "blocked")
            self.assertIn("schema validation failed", blocked_extra["reason"])

            bad_type_delta = {
                "phase_delta": "COMPLETE",
                "artifacts_added": "not-a-list",
                "handoff_summary": "Valid text.",
            }
            with patch("harness.harness.init_handler", return_value=bad_type_delta):
                blocked_type = run_step(ledger_path=ledger)
            self.assertEqual(blocked_type["status"], "blocked")
            self.assertIn("schema validation failed", blocked_type["reason"])

            persisted = load_state(ledger_path=ledger)
            self.assertEqual(persisted["phase"], "INIT_COMPLETE")
            self.assertEqual(len(persisted["audit_log"]), 1)

    def test_centralized_catalog_schemas_enforce_strict_draft_2020_12_structure(self) -> None:
        """All centralized catalog schemas enforce Draft 2020-12 and strict object bounds."""
        schemas_dir = Path("catalogs/schemas")
        array_wrapper_schemas = {
            "failures.json": "failures",
            "gates.json": "gates",
            "input_formats.json": "input_formats",
            "memory.json": "memory",
            "output_formats.json": "output_formats",
            "principles.json": "principles",
            "roles.json": "roles",
            "skills.json": "skills",
            "telemetry.json": "telemetry",
            "tools.json": "tools",
        }
        for filename, wrapper_key in array_wrapper_schemas.items():
            schema_path = schemas_dir / filename
            schema_text = schema_path.read_text(encoding="utf-8")
            self.assertEqual(negative_framing_detector(schema_text), [], filename)
            self.assertEqual(stateful_drift_detector(schema_text), [], filename)

            schema = load_schema(schema_path)
            self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
            self.assertIs(schema["additionalProperties"], False)
            self.assertEqual(schema["required"], [wrapper_key])
            item_schema = schema["properties"][wrapper_key]["items"]
            self.assertIs(item_schema["additionalProperties"], False)
            self.assertEqual(validate_payload({wrapper_key: []}, schema), [])
            self.assertTrue(validate_payload({wrapper_key: [], "extra": 1}, schema))
            self.assertTrue(validate_payload({wrapper_key: [{"extra": 1}]}, schema))

    def test_step2_schemas_enforce_required_fields_numbers_and_union_types(self) -> None:
        """Step 2 tools, gates, memory, and telemetry schemas enforce strict bounds."""
        schemas_dir = Path("catalogs/schemas")

        memory_schema = load_schema(schemas_dir / "memory.json")
        valid_memory = {
            "memory": [
                {
                    "memory_id": "local-ledger",
                    "memory_backend": "disk_ledger",
                    "access_mode": "read_write",
                    "namespace_scope": "repository",
                    "recency_weight": 0.75,
                    "min_similarity_score": 0.5,
                    "max_items": 20,
                    "ttl_seconds": 0,
                }
            ]
        }
        self.assertEqual(validate_payload(valid_memory, memory_schema), [])
        bad_memory = {
            "memory": [{**valid_memory["memory"][0], "recency_weight": 1.5}],
        }
        self.assertTrue(validate_payload(bad_memory, memory_schema))

        telemetry_schema = load_schema(schemas_dir / "telemetry.json")
        valid_telemetry = {
            "telemetry": [
                {
                    "telemetry_id": "default-otel",
                    "trace_level": "standard",
                    "export_targets": ["opentelemetry", "langfuse"],
                    "alert_on_cost_usd": 5.0,
                    "alert_on_latency_ms": 3000,
                    "redact_pii": True,
                }
            ]
        }
        self.assertEqual(validate_payload(valid_telemetry, telemetry_schema), [])
        bad_telemetry = {
            "telemetry": [{**valid_telemetry["telemetry"][0], "alert_on_cost_usd": -1.0}],
        }
        self.assertTrue(validate_payload(bad_telemetry, telemetry_schema))

    def test_migrated_tools_and_gates_catalogs_validate_against_schemas(self) -> None:
        """Migrated tools.json and gates.json pass strict schema, contract, and framing checks."""
        tools_path = Path("catalogs/tools.json")
        gates_path = Path("catalogs/gates.json")
        tools_text = tools_path.read_text(encoding="utf-8")
        gates_text = gates_path.read_text(encoding="utf-8")
        self.assertEqual(negative_framing_detector(tools_text), [])
        self.assertEqual(stateful_drift_detector(tools_text), [])
        self.assertEqual(negative_framing_detector(gates_text), [])
        self.assertEqual(stateful_drift_detector(gates_text), [])

        tools_data = json.loads(tools_text)
        gates_data = json.loads(gates_text)
        self.assertEqual(
            validate_payload(tools_data, load_schema(Path("catalogs/schemas/tools.json"))),
            [],
        )
        self.assertEqual(
            validate_payload(gates_data, load_schema(Path("catalogs/schemas/gates.json"))),
            [],
        )

        tool_ids = {entry["tool_id"] for entry in tools_data["tools"]}
        self.assertTrue({"ruff", "mypy", "vulture", "deptry", "pydantic"}.issubset(tool_ids))

        gate_ids = {entry["check_id"] for entry in gates_data["gates"]}
        self.assertTrue(
            {
                "negative_framing_detector",
                "structural_validator",
                "stateful_drift_detector",
                "handoff_presence_gate",
                "gate_ratchet_check",
            }.issubset(gate_ids)
        )

        contracts = load_agnostic_contracts(tools_path)
        self.assertIn("ruff", contracts.get("lint", set()))
        self.assertIn("mypy", contracts.get("type_check", set()))
        self.assertIn("opentelemetry", contracts.get("tracing", set()))
        self.assertIn("tenacity", contracts.get("retry", set()))


if __name__ == "__main__":
    unittest.main()
