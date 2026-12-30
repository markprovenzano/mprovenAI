"""Unit tests for Milestone 2 context projection purity and step-decision validation."""

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mprovenAI.harness.catalog_hygiene import iter_catalog_source_files, load_catalog_payload
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.harness import load_state, run_step
from mprovenAI.harness.run_gates import load_agnostic_contracts, projected_prompt_history_check
from mprovenAI.harness.validate import (
    STEP_DECISION_SCHEMA_PATH,
    load_schema,
    validate_payload,
    validate_step_decision,
)
from mprovenAI.projection import (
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
            with patch("mprovenAI.harness.harness.init_handler", return_value=extra_field_delta):
                blocked_extra = run_step(ledger_path=ledger)
            self.assertEqual(blocked_extra["status"], "blocked")
            self.assertIn("schema validation failed", blocked_extra["reason"])

            bad_type_delta = {
                "phase_delta": "COMPLETE",
                "artifacts_added": "not-a-list",
                "handoff_summary": "Valid text.",
            }
            with patch("mprovenAI.harness.harness.init_handler", return_value=bad_type_delta):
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
            "harnesses.json": "harnesses",
            "input_formats.json": "input_formats",
            "memory.json": "memory",
            "models.json": "models",
            "output_formats.json": "output_formats",
            "principles.json": "principles",
            "resilience.json": "resilience",
            "roles.json": "roles",
            "routers.json": "routers",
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
        tools_sources = iter_catalog_source_files(tools_path)
        gates_sources = iter_catalog_source_files(gates_path)
        self.assertTrue(tools_sources)
        self.assertTrue(gates_sources)
        tools_text = "\n".join(src.read_text(encoding="utf-8") for src in tools_sources)
        gates_text = "\n".join(src.read_text(encoding="utf-8") for src in gates_sources)
        self.assertEqual(negative_framing_detector(tools_text), [])
        self.assertEqual(stateful_drift_detector(tools_text), [])
        self.assertEqual(negative_framing_detector(gates_text), [])
        self.assertEqual(stateful_drift_detector(gates_text), [])

        tools_data, tools_err = load_catalog_payload(tools_path)
        gates_data, gates_err = load_catalog_payload(gates_path)
        self.assertIsNone(tools_err)
        self.assertIsNone(gates_err)
        assert tools_data is not None
        assert gates_data is not None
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

    def test_step3_schemas_enforce_required_fields_bounds_and_nullable_types(self) -> None:
        """Step 3 models, harnesses, routers, and resilience schemas enforce strict bounds."""
        schemas_dir = Path("catalogs/schemas")

        models_schema = load_schema(schemas_dir / "models.json")
        valid_model_entry = {
            "model_id": "sample_model",
            "provider": "local_gpu",
            "endpoint_url": None,
            "fallback_chain": ["backup_model"],
            "context_window": 32768,
            "max_output_tokens": 4096,
            "supports_structured_outputs": True,
            "supports_tool_calling": True,
            "supports_vision": False,
            "reasoning_effort": None,
            "cost_per_1m_input": 0.0,
            "cost_per_1m_output": 0.0,
            "tier": "local",
            "rpm_limit": 0,
            "tpm_limit": 0,
            "temperature": 0.0,
            "top_p": 1.0,
            "stop_sequences": ["</end>"],
            "timeout_seconds": 60,
        }
        self.assertEqual(validate_payload({"models": [valid_model_entry]}, models_schema), [])
        self.assertTrue(
            validate_payload(
                {"models": [{**valid_model_entry, "temperature": 2.5}]},
                models_schema,
            )
        )
        self.assertTrue(
            validate_payload(
                {"models": [{**valid_model_entry, "reasoning_effort": "extreme"}]},
                models_schema,
            )
        )
        self.assertTrue(
            validate_payload(
                {"models": [{**valid_model_entry, "extra_key": True}]},
                models_schema,
            )
        )

        harnesses_schema = load_schema(schemas_dir / "harnesses.json")
        valid_harness_entry = {
            "harness_id": "dev",
            "harness_type": "dev",
            "max_iterations": 10,
            "max_tool_calls_per_turn": 4,
            "environment": "local",
            "network_access": "disabled",
            "filesystem_mount": "read_only",
            "stop_conditions": ["ledger_phase_complete"],
            "loop_detection_threshold": 3,
            "max_wall_clock_seconds": 120,
            "human_approval_gate": True,
            "default_loop_topology_id": "deterministic_six_step",
        }
        self.assertEqual(
            validate_payload({"harnesses": [valid_harness_entry]}, harnesses_schema),
            [],
        )
        self.assertTrue(
            validate_payload(
                {"harnesses": [{**valid_harness_entry, "max_iterations": 0}]},
                harnesses_schema,
            )
        )

        routers_schema = load_schema(schemas_dir / "routers.json")
        valid_router_entry = {
            "router_id": "deterministic_rule_router",
            "router_type": "deterministic_rule",
            "confidence_threshold": 1.0,
            "default_fallback_target": "init_handler",
            "tie_breaker_rule": "first_catalog_order",
            "visible_fields": ["phase"],
            "log_routing_rationale": True,
            "cache_routing_decision": True,
        }
        self.assertEqual(
            validate_payload({"routers": [valid_router_entry]}, routers_schema),
            [],
        )
        self.assertTrue(
            validate_payload(
                {"routers": [{**valid_router_entry, "confidence_threshold": 1.5}]},
                routers_schema,
            )
        )

        resilience_schema = load_schema(schemas_dir / "resilience.json")
        valid_resilience_entry = {
            "policy_id": "deterministic_gate_block",
            "retry_triggers": ["schema_validation_failed"],
            "escalation_sequence": ["block_step", "preserve_ledger"],
            "inject_error_trace": True,
            "expand_context_on_retry": False,
            "temperature_bump": 0.0,
        }
        self.assertEqual(
            validate_payload({"resilience": [valid_resilience_entry]}, resilience_schema),
            [],
        )
        self.assertTrue(
            validate_payload(
                {"resilience": [{**valid_resilience_entry, "temperature_bump": 1.5}]},
                resilience_schema,
            )
        )

    def test_migrated_granular_catalogs_validate_against_schemas(self) -> None:
        """Migrated granular catalogs pass strict schema, framing, and drift checks."""
        catalog_specs = [
            ("models.json", "models", "model_id", {"local_ollama_qwen3_8_27b"}),
            ("harnesses.json", "harnesses", "harness_id", {"dev", "prod"}),
            (
                "routers.json",
                "routers",
                "router_id",
                {"deterministic_rule_router", "litellm", "langgraph", "crewai"},
            ),
            (
                "resilience.json",
                "resilience",
                "policy_id",
                {"deterministic_gate_block", "model_fallback_escalation"},
            ),
            (
                "output_formats.json",
                "output_formats",
                "format_id",
                {"state_of_union_card", "compact_ledger_delta"},
            ),
            (
                "skills.json",
                "skills",
                "skill_id",
                {"init-microstep", "positive-framing", "compact-handoff"},
            ),
            (
                "failures.json",
                "failures",
                "failure_id",
                {"missing_handoff", "source_of_truth_mismatch", "negative_framing"},
            ),
        ]
        for filename, wrapper_key, id_key, expected_ids in catalog_specs:
            catalog_path = Path("catalogs") / filename
            schema_path = Path("catalogs/schemas") / filename
            for source_file in iter_catalog_source_files(catalog_path):
                catalog_text = source_file.read_text(encoding="utf-8")
                self.assertEqual(negative_framing_detector(catalog_text), [], str(source_file))
                self.assertEqual(stateful_drift_detector(catalog_text), [], str(source_file))

            catalog_data, load_err = load_catalog_payload(catalog_path)
            self.assertIsNone(load_err, filename)
            assert catalog_data is not None
            self.assertEqual(validate_payload(catalog_data, load_schema(schema_path)), [], filename)

            actual_ids = {entry[id_key] for entry in catalog_data[wrapper_key]}
            self.assertTrue(expected_ids.issubset(actual_ids), filename)

        self.assertFalse(Path("catalogs/choice.json").exists())
        self.assertFalse(Path("catalogs/failure.json").exists())


if __name__ == "__main__":
    unittest.main()
