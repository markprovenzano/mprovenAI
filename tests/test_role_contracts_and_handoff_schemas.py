"""Tests for typed inter-role handoff schemas, AuditVerdict, diff projection, and memory."""

from __future__ import annotations

import json
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import adapters
from adapters import (
    AUDIT_VERDICT_SCHEMA_PATH,
    HttpTransportResponse,
    classify_audit_verdict,
    classify_checker_agreement,
    run_drafter_checker_gate_loop,
    validate_audit_verdict,
)
from adapters.model_check_parts.cli import _build_arg_parser

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    module_boundary_check,
    module_size_cap_check,
    sandbox_boundary_check,
)
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.runtime_policy import RL_TRAJECTORY_SCHEMA_PATH, verify_telemetry_redaction
from mprovenAI.harness.validate import load_schema, validate_payload


def _load_catalog(rel_path: str) -> dict[str, Any]:
    payload, err = load_catalog_payload(Path(rel_path))
    if err is not None or payload is None:
        raise AssertionError(f"failed loading {rel_path}: {err}")
    return payload


def _valid_verdict(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "verdict": "approved",
        "agreed": True,
        "mismatches": [],
        "unverified_claims": [],
        "scope_violations": [],
        "blocking_gate_ids": [],
        "confidence": 0.94,
        "plain_english_summary": "Draft aligns cleanly with every target requirement.",
        "checked_files": ["adapters/model_check_parts/verdict.py"],
        "recommended_next_action": "Proceed to local gate verification.",
        "schema_maturity": "provisional",
    }
    payload.update(overrides)
    return payload


def _synthetic_models_catalog() -> dict[str, Any]:
    base = {
        "provider": "local_ollama",
        "adapter_type": "openai_compatible_local",
        "endpoint_url": "http://127.0.0.1:11434/v1/chat/completions",
        "upstream_model": "synthetic-local-model",
        "privacy_tier": "local_only",
        "context_window": 32768,
        "context_tier": "medium",
        "max_input_tokens": 16384,
        "delegation_tier": "standard_balanced",
        "capabilities": ["code_generation", "adversarial_critique", "json_schema_strict"],
        "allowed_harness_types": ["dev", "prod"],
        "status": "active",
    }
    return {
        "models": [
            {**base, "model_id": "s_drafter", "upstream_model": "alpha-v1"},
            {
                **base,
                "model_id": "s_checker",
                "provider": "synth_cloud",
                "privacy_tier": "cloud_zero_retention",
                "endpoint_url": "https://checker.invalid/v1/chat/completions",
                "upstream_model": "beta-v1",
            },
        ]
    }


def _mock_chat(content: str) -> HttpTransportResponse:
    body = json.dumps(
        {
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 24, "completion_tokens": 18},
        }
    )
    return HttpTransportResponse(status_code=200, body=body, headers={})


class TestHandoffSchemasAndCatalogs(unittest.TestCase):
    """Verify strict Draft 2020-12 handoff schemas and companion catalog additions."""

    def test_three_handoff_schemas_validate_strictly_and_register_in_output_formats(self) -> None:
        audit_schema = load_schema(AUDIT_VERDICT_SCHEMA_PATH)
        plan_schema = load_schema(Path("catalogs/schemas/execution_plan.json"))
        kickoff_schema = load_schema(Path("catalogs/schemas/session_kickoff_card.json"))
        for schema in (audit_schema, plan_schema, kickoff_schema):
            self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
            self.assertIs(schema["additionalProperties"], False)

        valid_audit = _valid_verdict()
        self.assertEqual(validate_payload(valid_audit, audit_schema), [])
        self.assertTrue(validate_payload({**valid_audit, "extra_key": 1}, audit_schema))
        no_conf = {k: v for k, v in valid_audit.items() if k != "confidence"}
        self.assertTrue(validate_payload(no_conf, audit_schema))

        step = {
            "step_id": "step-1",
            "role_id": "scoped_code_worker",
            "action": "Create verdict helper module.",
            "expected_artifact": "adapters/model_check_parts/verdict.py",
            "verification_check": "python -m mprovenAI.harness.run_gates",
        }
        plan: dict[str, Any] = {
            "plan_id": "plan-role-contracts-001",
            "goal_summary": "Add strict inter-role handoff schemas and fail-closed verdict checks.",
            "target_files": ["adapters/model_check_parts/verdict.py"],
            "steps": [step],
            "invariants": ["Keep src/mprovenAI/ free of adapters/ imports."],
            "exit_criteria": ["All local .venv gates and unit tests pass."],
            "plain_english_summary": "Implements strict handoff schemas and verdict checking.",
            "risk_flags": ["Keep evaluation.py within 400 lines."],
            "delegation_tier": "complex_reasoning",
            "schema_maturity": "provisional",
        }
        self.assertEqual(validate_payload(plan, plan_schema), [])
        for bad_plan in (
            {**plan, "target_files": []},
            {**plan, "exit_criteria": []},
            {**plan, "unexpected": True},
            {**plan, "steps": [{**step, "extra": "x"}]},
        ):
            self.assertTrue(validate_payload(bad_plan, plan_schema))

        kickoff: dict[str, Any] = {
            "repository": "markprovenzano/mprovenAI",
            "latest_main_sha": "5357a2a2c1e28b759b700d04b124e32b7a2b79ba",
            "open_prs": [],
            "top_roadmap_slices": ["thin-local-ui-and-edge-bridge"],
            "runtime_readiness_summary": "Local Ollama and cloud slots verified read-only.",
            "next_decisions": ["Implement role-contracts-and-handoff-schemas."],
            "plain_english_summary": "Repository is clean on main and ready for the next slice.",
            "verified_local_checks": ["run_gates", "unittest"],
            "pending_remote_checks": ["GitHub Actions CI"],
            "schema_maturity": "provisional",
        }
        self.assertEqual(validate_payload(kickoff, kickoff_schema), [])
        self.assertTrue(validate_payload({**kickoff, "next_decisions": []}, kickoff_schema))
        self.assertTrue(validate_payload({**kickoff, "extra_field": "bad"}, kickoff_schema))

        formats_data = _load_catalog("catalogs/output_formats.json")
        out_schema = load_schema(Path("catalogs/schemas/output_formats.json"))
        self.assertEqual(validate_payload(formats_data, out_schema), [])
        by_id = {entry["format_id"]: entry for entry in formats_data["output_formats"]}
        for fid in ("audit_verdict", "execution_plan", "session_kickoff_card"):
            self.assertEqual(by_id[fid]["schema_ref"], f"catalogs/schemas/{fid}.json")

    def test_diff_projection_templates_memory_scopes_and_roadmap_status(self) -> None:
        input_data = _load_catalog("catalogs/input_formats.json")
        in_schema = load_schema(Path("catalogs/schemas/input_formats.json"))
        self.assertEqual(validate_payload(input_data, in_schema), [])
        diff = {e["format_id"]: e for e in input_data["input_formats"]}["artifact_diff_slice"]
        self.assertEqual((diff["status"], diff["schema_maturity"]), ("active", "provisional"))
        self.assertLessEqual(diff["max_context_tokens"], 8192)

        tpl_data = _load_catalog("catalogs/templates.json")
        tpl_schema = load_schema(Path("catalogs/schemas/templates.json"))
        self.assertEqual(validate_payload(tpl_data, tpl_schema), [])
        tpl_by_id = {entry["id"]: entry for entry in tpl_data["templates"]}
        for tpl_id in (
            "role_preamble_block",
            "skill_contract_block",
            "audit_verdict_envelope_block",
            "session_kickoff_brief_block",
        ):
            self.assertEqual(tpl_by_id[tpl_id]["status"], "active")
            self.assertEqual(tpl_by_id[tpl_id]["template_kind"], "prompt_block")

        mem_data = _load_catalog("catalogs/memory.json")
        mem_schema = load_schema(Path("catalogs/schemas/memory.json"))
        self.assertEqual(validate_payload(mem_data, mem_schema), [])
        mem_by_id = {entry["memory_id"]: entry for entry in mem_data["memory"]}
        for mid in (
            "ephemeral_run_scratchpad",
            "artifact_pointer_store",
            "local_markdown_knowledge",
        ):
            self.assertEqual(mem_by_id[mid]["status"], "planned")
            self.assertTrue(mem_by_id[mid]["adapter_type"].startswith("local_"))

        completed = _load_catalog("catalogs/roadmap_completed.json")
        by_slice = {entry["slice_id"]: entry for entry in completed["completed_slices"]}
        self.assertEqual(by_slice["role-contracts-and-handoff-schemas"]["status"], "completed")
        self.assertEqual(by_slice["role-contracts-and-handoff-schemas"]["pr_ref"], "#108")

        for blob in (input_data, tpl_data, mem_data):
            text = json.dumps(blob, sort_keys=True)
            self.assertEqual(negative_framing_detector(text), [])
            self.assertEqual(stateful_drift_detector(text), [])


class TestAuditVerdictEvaluationAndGateLoop(unittest.TestCase):
    """Verify fail-closed AuditVerdict validation, classification, CLI flag, and gate-loop flow."""

    def test_validate_and_classify_audit_verdict_across_outcomes_and_contradictions(self) -> None:
        approved = _valid_verdict()
        self.assertEqual(validate_audit_verdict(approved), [])
        self.assertEqual(
            classify_audit_verdict(approved), ("agreed", approved["plain_english_summary"])
        )

        changes = _valid_verdict(
            verdict="changes_requested",
            agreed=False,
            mismatches=["Expected plain-English summary for missing file."],
            plain_english_summary="Update summary to match observed file diff.",
        )
        self.assertEqual(validate_audit_verdict(changes), [])
        self.assertEqual(
            classify_audit_verdict(changes),
            ("disagreement_flagged", changes["plain_english_summary"]),
        )

        blocked = _valid_verdict(
            verdict="blocked",
            agreed=False,
            blocking_gate_ids=["module_boundary_check"],
            plain_english_summary="Module boundary violation requires resolution.",
        )
        self.assertEqual(validate_audit_verdict(blocked), [])
        self.assertEqual(
            classify_audit_verdict(blocked), ("blocked", blocked["plain_english_summary"])
        )

        bad_claims = _valid_verdict(
            verdict="approved", agreed=True, unverified_claims=["Claimed tests ran without proof."]
        )
        bad_scope = _valid_verdict(
            verdict="approved", agreed=True, scope_violations=["Modified unrelated docs file."]
        )
        self.assertTrue(validate_audit_verdict(bad_claims))
        self.assertTrue(validate_audit_verdict(bad_scope))
        self.assertEqual(classify_audit_verdict(bad_claims)[0], "blocked")
        self.assertEqual(classify_audit_verdict(bad_scope, strict_audit_verdict=True)[0], "blocked")

        strict_missing, msg_missing = classify_audit_verdict(None, strict_audit_verdict=True)
        strict_bad, msg_bad = classify_audit_verdict({"agreed": True}, strict_audit_verdict=True)
        self.assertEqual((strict_missing, strict_bad), ("blocked", "blocked"))
        self.assertIn("AuditVerdict", msg_missing)
        self.assertIn("validation", msg_bad)
        self.assertEqual(classify_audit_verdict({"agreed": True}), (None, ""))

    def test_gate_loop_expect_audit_verdict_supersedes_regex_and_fails_closed(self) -> None:
        verdict = _valid_verdict(
            verdict="changes_requested",
            agreed=False,
            unverified_claims=["Draft referenced a benchmark omitted from input."],
            plain_english_summary="Fully aligned wording aside, one claim lacks evidence.",
        )
        captured: list[dict[str, Any]] = []

        def mock_transport(
            _url: str, _headers: Mapping[str, str], body: bytes, _timeout: int
        ) -> HttpTransportResponse:
            captured.append(json.loads(body.decode("utf-8")))
            text = (
                "Concise positive draft grounded in input."
                if len(captured) == 1
                else json.dumps(verdict)
            )
            return _mock_chat(text)

        report = run_drafter_checker_gate_loop(
            "Summarize the module change clearly.",
            "Input: verdict.py validates AuditVerdict JSON.",
            drafter_slot_id="s_drafter",
            checker_slot_id="s_checker",
            models_catalog=_synthetic_models_catalog(),
            expect_audit_verdict=True,
            http_transport=mock_transport,
        )
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["agreement_status"], "disagreement_flagged")
        self.assertEqual(report["agreement_summary"], verdict["plain_english_summary"])
        self.assertEqual(captured[1].get("response_format"), {"type": "json_object"})
        traj = report["rl_trajectory_record"]
        self.assertEqual(validate_payload(traj, load_schema(RL_TRAJECTORY_SCHEMA_PATH)), [])
        self.assertEqual(verify_telemetry_redaction(traj, check_pii=True), [])

        calls = 0

        def bad_transport(
            _url: str, _headers: Mapping[str, str], _body: bytes, _timeout: int
        ) -> HttpTransportResponse:
            nonlocal calls
            calls += 1
            return _mock_chat("Clean draft." if calls == 1 else json.dumps({"agreed": True}))

        blocked = run_drafter_checker_gate_loop(
            "Summarize the change.",
            "Input text.",
            drafter_slot_id="s_drafter",
            checker_slot_id="s_checker",
            models_catalog=_synthetic_models_catalog(),
            expect_audit_verdict=True,
            http_transport=bad_transport,
        )
        self.assertEqual((blocked["status"], blocked["agreement_status"]), ("blocked", "blocked"))
        self.assertIn("AuditVerdict", blocked["agreement_summary"])

        parsed = _build_arg_parser().parse_args(["--gate-loop", "--expect-audit-verdict"])
        self.assertTrue(parsed.expect_audit_verdict)
        self.assertIs(adapters.validate_audit_verdict, validate_audit_verdict)
        self.assertIs(adapters.classify_audit_verdict, classify_audit_verdict)
        self.assertIs(adapters.classify_checker_agreement, classify_checker_agreement)

    def test_module_size_complexity_and_boundary_invariants(self) -> None:
        new_modules = [
            Path("adapters/model_check_parts/verdict.py"),
            Path("tests/test_role_contracts_and_handoff_schemas.py"),
        ]
        for path in new_modules:
            self.assertLessEqual(len(path.read_text(encoding="utf-8").splitlines()), 350, str(path))

        checked = [
            *new_modules,
            Path("adapters/model_check_parts/evaluation.py"),
            Path("adapters/model_check_parts/gate_loop.py"),
            Path("adapters/model_check_parts/loop_fallback.py"),
            Path("adapters/model_check_parts/cli.py"),
            Path("src/mprovenAI/harness/validate.py"),
        ]
        self.assertEqual(complexity_cap_check(checked, max_complexity=10), [])
        self.assertEqual(module_size_cap_check(checked, 400), [])
        self.assertEqual(module_boundary_check(Path(".")), [])
        self.assertEqual(sandbox_boundary_check(Path(".")), [])


if __name__ == "__main__":
    unittest.main()
