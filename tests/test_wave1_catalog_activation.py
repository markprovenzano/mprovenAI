"""Wave 1 catalog activation, prompt assembly, feedback refresh, and summary card."""

from __future__ import annotations

import os
import tempfile
import unittest
from collections.abc import Mapping
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters.eval_parts.cli import main
from adapters.eval_parts.scoring.baseline import build_benchmark_summary
from adapters.eval_sweep import summarize_sweep_results
from adapters.ingest_parts.sanitizer import sanitize_candidate_entry
from adapters.model_check_parts.loop_fallback import is_recoverable_slot_failure
from adapters.model_check_parts.prompt_assembly import (
    assemble_session_kickoff,
    assemble_workflow_preamble,
)
from adapters.model_check_parts.reports import format_model_check_summary
from adapters.model_check_parts.verdict import (
    RoleAttemptHooks,
    run_role_with_bounded_verdict_repair,
)
from adapters.quota import format_quota_governor_lines
from adapters.quota_parts.state import current_catalog_bucket_keys

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import select_next_roadmap_slice
from mprovenAI.harness.validate import load_schema, validate_payload

_SHA = "17cceacd5d1ac20554e118bdf06bb005ff640c8b"


def _load(rel: str) -> dict[str, Any]:
    payload, err = load_catalog_payload(Path(rel))
    if err is not None or payload is None:
        raise AssertionError(err or rel)
    return payload


class Wave1CatalogActivationTests(unittest.TestCase):
    def test_promoted_entries_are_active_and_pass_ingest_sanitization(self) -> None:
        skills = _load("catalogs/skills.json")
        schema = load_schema(Path("catalogs/schemas/skills.json"))
        self.assertEqual(validate_payload(skills, schema), [])
        by_id = {item["skill_id"]: item for item in skills["skills"]}
        for skill_id in ("strict-json-self-repair", "structured-diff-review"):
            entry = by_id[skill_id]
            self.assertEqual(entry["status"], "active")
            staged = {**entry, "status": "planned", "version": "0.1.0"}
            result = sanitize_candidate_entry("skills", staged, source="manual")
            self.assertTrue(result["safe"], result["reasons"])
        roles = {item["role_id"]: item for item in _load("catalogs/roles.json")["roles"]}
        self.assertEqual(roles["scoped_code_worker"]["status"], "active")
        critic = roles["structured_critic_checker"]
        self.assertEqual(critic["default_output_format_id"], "audit_verdict")
        formats = {
            item["format_id"]: item
            for item in _load("catalogs/output_formats.json")["output_formats"]
        }
        self.assertEqual(formats["audit_verdict"]["status"], "active")
        self.assertEqual(formats["execution_plan"]["status"], "active")
        self.assertEqual(formats["session_kickoff_card"]["status"], "active")
        self.assertLessEqual(formats["audit_verdict"]["max_output_tokens"], 512)
        templates = {item["id"]: item for item in _load("catalogs/templates.json")["templates"]}
        for template_id in (
            "role_preamble_block",
            "skill_contract_block",
            "audit_verdict_envelope_block",
            "session_kickoff_brief_block",
        ):
            self.assertEqual(templates[template_id]["status"], "active")
            self.assertTrue(Path(templates[template_id]["path"]).is_file())

    def test_prompt_assembly_binds_compact_audit_contract_without_provider_names(self) -> None:
        checker = assemble_workflow_preamble("mismatch_checker")
        drafter = assemble_workflow_preamble("drafter")
        kickoff = assemble_session_kickoff(
            {
                "repository": "markprovenzano/mprovenAI",
                "latest_main_sha": _SHA,
                "open_prs": "#120",
                "top_roadmap_slices": "catalog-wave1-skills-roles-and-formats",
                "runtime_readiness_summary": "Local gates ready.",
            }
        )
        self.assertIn("plain_english_summary", checker)
        self.assertIn("Required keys only", checker)
        self.assertIn("Skill strict-json-self-repair", drafter)
        self.assertIn(_SHA, kickoff)
        blob = f"{checker}\n{drafter}\n{kickoff}".lower()
        for token in ("groq", "nvidia", "openai", "gemini", "ollama"):
            self.assertNotIn(token, blob)

    def test_benchmark_refreshes_isolated_feedback_and_keeps_explicit_path(self) -> None:
        def runner(**_kwargs: Any) -> dict[str, Any]:
            return {
                "status": "ok",
                "routing_feedback": {"slot_outcomes": [{"slot_id": "slot_a"}]},
                "benchmark": {"suite_id": "wave1", "pass_rate": 1.0},
            }

        ledger = Path("ledger/routing_feedback.json")
        before = ledger.read_text(encoding="utf-8") if ledger.is_file() else None
        with tempfile.TemporaryDirectory() as tmp:
            isolated = Path(tmp) / "routing_feedback.json"
            explicit = Path(tmp) / "explicit.json"
            env = {"MPROVEN_ROUTING_FEEDBACK_PATH": str(isolated)}
            with patch.dict(os.environ, env, clear=False), redirect_stdout(StringIO()):
                self.assertEqual(main(["--benchmark"], sweep_runner=runner), 0)
            self.assertTrue(isolated.is_file())
            self.assertIn("slot_outcomes", isolated.read_text(encoding="utf-8"))
            isolated.unlink()
            with patch.dict(os.environ, env, clear=False), redirect_stdout(StringIO()):
                self.assertEqual(
                    main(["--benchmark", "--feedback-out", str(explicit)], sweep_runner=runner),
                    0,
                )
            self.assertFalse(isolated.exists())
            self.assertTrue(explicit.is_file())
        self.assertEqual(ledger.read_text(encoding="utf-8") if ledger.is_file() else None, before)

    def test_suite_floor_lands_on_sweep_and_benchmark_summaries(self) -> None:
        run = {
            "slot_id": "slot_a",
            "case_id": "case_a",
            "status": "ok",
            "agreement_status": "agreed",
            "benchmark_passed": True,
            "latency_ms": 40,
            "pareto_viability_floor": 0.7,
            "pass_rate": 1.0,
        }
        summary = summarize_sweep_results([run])
        benchmark = build_benchmark_summary([run])
        self.assertEqual(summary["pareto_viability_floor"], 0.7)
        assert benchmark is not None
        self.assertEqual(benchmark["pareto_viability_floor"], 0.7)

    def test_summary_card_shows_routing_and_slot_errors(self) -> None:
        card = format_model_check_summary(
            {
                "status": "error",
                "routing_feedback_applied": False,
                "routing": {"router_id": "catalog_router", "quota_cooldowns_applied": True},
                "drafter": {
                    "status": "error",
                    "model_id": "slot_a",
                    "latency_ms": 0,
                    "error": {"failure_id": "provider_timeout", "detail": "pre-http timeout"},
                },
                "mismatch_checker": {
                    "status": "error",
                    "model_id": "slot_b",
                    "error": {"failure_id": "model_unavailable", "detail": "slot offline"},
                },
            }
        )
        self.assertIn(
            "Routing: slot_a -> slot_b | router=catalog_router | feedback=off | cooldowns=applied",
            card,
        )
        self.assertIn("Drafter error: provider_timeout — pre-http timeout", card)
        self.assertIn("Checker error: model_unavailable — slot offline", card)

    def test_zero_status_transport_fails_over_and_invalid_input_stops(self) -> None:
        self.assertTrue(
            is_recoverable_slot_failure(
                {"status": "error", "error": {"failure_id": "provider_timeout", "status_code": 0}}
            )
        )
        self.assertFalse(
            is_recoverable_slot_failure(
                {
                    "status": "error",
                    "error": {
                        "failure_id": "invalid_input",
                        "detail": "prompt or input_text is required",
                    },
                }
            )
        )
        calls: list[str] = []

        def invoke(slot: str, _role: str, _prompt: str, _payload: str, _ctx: Any) -> dict[str, Any]:
            calls.append(slot)
            if slot == "slot_a":
                return {
                    "status": "error",
                    "latency_ms": 0,
                    "error": {
                        "failure_id": "provider_timeout",
                        "status_code": 0,
                        "detail": "timeout",
                    },
                }
            return {"status": "ok", "output_text": "recovered"}

        state: dict[str, Any] = {
            "attempted_models": [],
            "failed_slots": set(),
            "failover_occurred": False,
            "routing": {},
            "working_usage": {"models": []},
            "checker_input": "",
        }
        ctx = {
            "drafter_slot_id": None,
            "checker_slot_id": None,
            "prompt": "Draft.",
            "input_text": "Input.",
            "checker_prompt": "Check.",
            "expect_audit_verdict": False,
        }
        hooks = RoleAttemptHooks(
            invoke_slot=invoke,
            resolve_next=lambda _role, _state, _ctx: ("slot_b", {"model_id": "slot_b"}),
            recoverable=is_recoverable_slot_failure,
            degrade=lambda usage, _slot: dict(usage) if isinstance(usage, Mapping) else None,
        )
        slot, report = run_role_with_bounded_verdict_repair("drafter", "slot_a", state, ctx, hooks)
        self.assertEqual((slot, report["status"], calls), ("slot_b", "ok", ["slot_a", "slot_b"]))

        calls.clear()

        def invalid(
            slot_id: str, _role: str, _prompt: str, _payload: str, _ctx: Any
        ) -> dict[str, Any]:
            calls.append(slot_id)
            return {
                "status": "error",
                "error": {
                    "failure_id": "invalid_input",
                    "detail": "prompt or input_text is required for model check execution",
                },
            }

        stopped, failed = run_role_with_bounded_verdict_repair(
            "drafter",
            "slot_a",
            state,
            ctx,
            RoleAttemptHooks(invalid, hooks.resolve_next, hooks.recoverable, hooks.degrade),
        )
        self.assertEqual(stopped, "slot_a")
        self.assertEqual(failed["error"]["failure_id"], "invalid_input")
        self.assertIn("prompt or input_text is required", failed["error"]["detail"])
        self.assertEqual(calls, ["slot_a"])

    def test_quota_card_hides_idle_orphan_buckets(self) -> None:
        catalog_key = sorted(current_catalog_bucket_keys())[0]
        lines = format_quota_governor_lines(
            {
                "buckets": [
                    {
                        "bucket_key": "legacy-orphan-bucket",
                        "concurrency": 1,
                        "quota_source": "catalog_fallback",
                        "cooldown_seconds": 0,
                        "pressure_count": 0,
                    },
                    {
                        "bucket_key": "google_gemini|generativelanguage.googleapis.com|legacy",
                        "concurrency": 1,
                        "quota_source": "provider_header",
                        "cooldown_seconds": 0.0,
                        "pressure_count": 4,
                    },
                    {
                        "bucket_key": catalog_key,
                        "concurrency": 2,
                        "quota_source": "catalog_fallback",
                        "cooldown_seconds": 0,
                        "pressure_count": 0,
                    },
                    {
                        "bucket_key": "legacy-hot-bucket",
                        "concurrency": 1,
                        "quota_source": "provider_header",
                        "cooldown_seconds": 3,
                        "pressure_count": 1,
                    },
                ]
            }
        )
        card = "\n".join(lines)
        self.assertIn("Quota governor:", card)
        self.assertIn(catalog_key, card)
        self.assertIn("legacy-hot-bucket", card)
        self.assertNotIn("legacy-orphan-bucket", card)
        self.assertNotIn("google_gemini|generativelanguage.googleapis.com|legacy", card)

    def test_quota_routing_slice_is_archived_and_wave1_ranks_first(self) -> None:
        forward = {item["slice_id"] for item in _load("catalogs/roadmap.json")["slices"]}
        archived = {
            item["slice_id"]: item
            for item in _load("catalogs/roadmap_completed.json")["completed_slices"]
        }
        self.assertNotIn("quota-and-pareto-aware-live-routing", forward)
        done = archived["quota-and-pareto-aware-live-routing"]
        self.assertEqual(
            (done["status"], done["pr_ref"], done["merged_commit"]),
            ("completed", "#119", _SHA),
        )
        wave1 = archived["catalog-wave1-skills-roles-and-formats"]
        self.assertEqual(
            (wave1["status"], wave1["pr_ref"], wave1["merged_commit"]),
            ("completed", "#120", "24483ee13d20b2e24dd8edf0d60f4e77498ca29b"),
        )
        self.assertNotIn("catalog-wave1-skills-roles-and-formats", forward)
        selected = select_next_roadmap_slice(Path("."), include_in_progress=True)
        planned = select_next_roadmap_slice(Path("."))
        self.assertIn(selected["selected_slice"]["slice_id"], forward)
        self.assertIn(
            selected["selected_slice"]["priority_tier"], {"immediate", "near_term", "later"}
        )
        self.assertEqual(
            planned["selected_slice"]["slice_id"],
            selected["selected_slice"]["slice_id"],
        )


if __name__ == "__main__":
    unittest.main()
