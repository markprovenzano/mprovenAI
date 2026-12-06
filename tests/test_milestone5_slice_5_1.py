"""Unit tests for Milestone 5 Slice 5.1 schema hygiene and guardrail fixes."""

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from mprovenAI.harness.code_checks import module_boundary_check, scan_text_for_secrets
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.harness import run_step
from mprovenAI.harness.validate import STEP_DECISION_SCHEMA_PATH, load_schema, validate_payload

COMPACT_DELTA_SCHEMA_PATH = Path("catalogs/schemas/compact_ledger_delta.json")
RL_TRAJECTORY_SCHEMA_PATH = Path("catalogs/schemas/rl_trajectory_record.json")
OUTPUT_FORMATS_CATALOG_PATH = Path("catalogs/output_formats.json")
MODELS_CATALOG_PATH = Path("catalogs/models.json")


class TestSlice51SchemaHygiene(unittest.TestCase):
    """Verify RL trajectory schema wiring and compact delta minLength alignment."""

    def test_rl_trajectory_record_schema_ref_and_event_validation(self) -> None:
        """rl_trajectory_record points to its dedicated schema and validates live events."""
        formats_data = json.loads(OUTPUT_FORMATS_CATALOG_PATH.read_text(encoding="utf-8"))
        rl_entries = [
            entry
            for entry in formats_data["output_formats"]
            if entry.get("format_id") == "rl_trajectory_record"
        ]
        self.assertEqual(len(rl_entries), 1)
        self.assertEqual(
            rl_entries[0]["schema_ref"],
            "catalogs/schemas/rl_trajectory_record.json",
        )
        self.assertTrue(RL_TRAJECTORY_SCHEMA_PATH.is_file())

        schema_text = RL_TRAJECTORY_SCHEMA_PATH.read_text(encoding="utf-8")
        self.assertEqual(negative_framing_detector(schema_text), [])
        self.assertEqual(stateful_drift_detector(schema_text), [])

        schema = load_schema(RL_TRAJECTORY_SCHEMA_PATH)
        self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
        self.assertIs(schema["additionalProperties"], False)

        captured: list[dict[str, Any]] = []
        with tempfile.TemporaryDirectory() as tmp_dir:
            result = run_step(
                ledger_path=Path(tmp_dir) / "current.json",
                goal={"complexity": "high_stakes"},
                adversarial_reviewer=lambda _ctx: True,
                approval_callback=lambda _payload: True,
                telemetry_callback=lambda event: captured.append(dict(event)),
            )
        self.assertEqual(result["status"], "committed")
        self.assertEqual(len(captured), 1)
        self.assertEqual(validate_payload(captured[0], schema), [])

        extended_event = {
            **captured[0],
            "episode_id": "ep-001",
            "step_index": 1,
            "timestamp_utc": "2026-12-06T15:00:00Z",
            "policy_mode": "shadow_eval",
            "router_id": "deterministic_rule_router",
            "selected_model_id": None,
            "propensity_score": 1.0,
            "stages_executed": ["load_state", "project_context", "pre_call_gates"],
            "failure_ids": [],
            "latency_ms": 12,
            "estimated_cost_usd": 0.0,
        }
        self.assertEqual(validate_payload(extended_event, schema), [])
        self.assertTrue(validate_payload({**captured[0], "extra_key": True}, schema))
        self.assertTrue(validate_payload({**captured[0], "status": "unknown"}, schema))
        self.assertTrue(validate_payload({**captured[0], "propensity_score": 1.5}, schema))
        self.assertTrue(validate_payload({**captured[0], "harness_id": ""}, schema))

    def test_compact_ledger_delta_aligns_min_length_with_step_decision(self) -> None:
        """compact_ledger_delta.json enforces minLength: 1 matching step_decision.json."""
        compact_schema = load_schema(COMPACT_DELTA_SCHEMA_PATH)
        step_schema = load_schema(STEP_DECISION_SCHEMA_PATH)

        for field in ("phase_delta", "handoff_summary"):
            self.assertEqual(
                compact_schema["properties"][field]["minLength"],
                step_schema["properties"][field]["minLength"],
            )
            self.assertEqual(compact_schema["properties"][field]["minLength"], 1)

        self.assertEqual(
            compact_schema["properties"]["artifacts_added"]["items"]["minLength"],
            step_schema["properties"]["artifacts_added"]["items"]["minLength"],
        )
        self.assertEqual(
            compact_schema["properties"]["artifacts_added"]["items"]["minLength"],
            1,
        )

        valid_delta = {
            "phase_delta": "INIT_COMPLETE",
            "artifacts_added": ["src/mprovenAI/harness/code_checks.py"],
            "handoff_summary": "Outcome: schema bounds aligned.",
        }
        self.assertEqual(validate_payload(valid_delta, compact_schema), [])
        self.assertTrue(validate_payload({**valid_delta, "phase_delta": ""}, compact_schema))
        self.assertTrue(validate_payload({**valid_delta, "handoff_summary": ""}, compact_schema))
        self.assertTrue(validate_payload({**valid_delta, "artifacts_added": [""]}, compact_schema))


class TestSlice51BoundaryAndSecretGuardrails(unittest.TestCase):
    """Verify relative-import, stdlib-purity, and LLM API key secret scanning guardrails."""

    def test_module_boundary_check_blocks_relative_and_io_network_imports(self) -> None:
        """module_boundary_check catches relative escapes, harness refs, and I/O stdlib leaks."""
        self.assertEqual(module_boundary_check(Path(".")), [])

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            proj_dir = root / "src" / "mprovenAI" / "projection"
            harness_dir = root / "src" / "mprovenAI" / "harness"
            proj_dir.mkdir(parents=True)
            harness_dir.mkdir(parents=True)

            # Pure internal relative import stays clean.
            (proj_dir / "pure_helper.py").write_text(
                "from . import project\nfrom copy import deepcopy\n",
                encoding="utf-8",
            )
            self.assertEqual(module_boundary_check(root), [])

            # Relative imports crossing into harness or escaping package root fail.
            (proj_dir / "rel_harness.py").write_text(
                "from ..harness import gates\nfrom .. import harness\n",
                encoding="utf-8",
            )
            (proj_dir / "rel_escape.py").write_text(
                "from ....outside import leaked\n",
                encoding="utf-8",
            )
            # Restricted I/O and network stdlib modules inside projection fail.
            (proj_dir / "io_leak.py").write_text(
                "import os\nfrom pathlib import Path\nimport urllib.request\n",
                encoding="utf-8",
            )
            # Relative adapter import and root escape inside harness fail.
            (harness_dir / "rel_adapter.py").write_text(
                "from ..adapters import llm\nfrom ....outside import raw\n",
                encoding="utf-8",
            )

            violations = module_boundary_check(root)
            self.assertTrue(
                any("rel_harness.py" in item and "mprovenAI.harness" in item for item in violations)
            )
            self.assertTrue(
                any("rel_escape.py" in item and "relative-escape" in item for item in violations)
            )
            self.assertTrue(any("io_leak.py" in item and "'os'" in item for item in violations))
            self.assertTrue(
                any("io_leak.py" in item and "'pathlib'" in item for item in violations)
            )
            self.assertTrue(
                any("io_leak.py" in item and "'urllib.request'" in item for item in violations)
            )
            self.assertTrue(
                any(
                    "rel_adapter.py" in item and "forbidden adapter import" in item
                    for item in violations
                )
            )
            self.assertTrue(
                any("rel_adapter.py" in item and "relative-escape" in item for item in violations)
            )

    def test_secret_scanner_detects_llm_provider_api_key_prefixes(self) -> None:
        """Secret scanner catches major LLM API key prefixes while keeping models planned."""
        synthetic_tokens = [
            ("openai_api_key", "".join(["sk-proj-", "a" * 24])),
            ("openai_legacy_api_key", "".join(["sk-", "a" * 32])),
            ("anthropic_api_key", "".join(["sk-ant-api03-", "a" * 24])),
            ("xai_api_key", "".join(["xai-", "a" * 24])),
            ("groq_api_key", "".join(["gsk_", "a" * 24])),
            ("huggingface_token", "".join(["hf_", "a" * 24])),
        ]
        for expected_label, token in synthetic_tokens:
            hits = scan_text_for_secrets(f"credential={token}")
            self.assertIn(expected_label, hits, expected_label)

        self.assertEqual(scan_text_for_secrets("Affirmative documentation without tokens."), [])

        models_data = json.loads(MODELS_CATALOG_PATH.read_text(encoding="utf-8"))
        active_models = [
            entry for entry in models_data["models"] if entry.get("status") == "active"
        ]
        self.assertEqual(active_models, [])


if __name__ == "__main__":
    unittest.main()
