"""Unit tests for ingestion, mixed-hopper triage, local /v1 overrides, and eval splits."""

from __future__ import annotations

import json
import os
import re
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters.eval_parts.benchmarks.benchmarks import (
    benchmark_sweep_cases,
    grade_benchmark_response,
    load_eval_benchmarks,
)
from adapters.eval_parts.scoring.baseline import build_benchmark_summary, compare_eval_baseline
from adapters.eval_parts.scoring.digest import summarize_sweep_results
from adapters.ingest_parts.contract_export import render_ingestion_contract
from adapters.ingest_parts.pipeline import ingest_candidate_batch
from adapters.ingest_parts.sanitizer import sanitize_candidate_entry
from adapters.model_check_parts.http_flow import _decode_check_response, _decode_thinking_tokens
from adapters.onboarding_parts.discovery import discover_local_runtime_models
from adapters.onboarding_parts.slots import resolve_model_slot_profile
from adapters.transport import HttpTransportResponse
from adapters.triage_parts.classify import classify_item
from adapters.triage_parts.gdoc_reader import document_plain_text, items_from_hopper_text
from adapters.triage_parts.gdoc_stamp import stamp_label


def _heading_block(style: str, text: str) -> dict[str, Any]:
    return {
        "paragraph": {
            "paragraphStyle": {"namedStyleType": style},
            "elements": [{"textRun": {"content": f"{text}\n"}}],
        }
    }


def _para_block(text: str) -> dict[str, Any]:
    return {"paragraph": {"elements": [{"textRun": {"content": f"{text}\n"}}]}}


class IngestionSkeletonAndCoercionTests(unittest.TestCase):
    def test_exported_skeletons_pass_dry_run_ingest(self) -> None:
        contract = render_ingestion_contract(Path("."))
        self.assertIn("Inline skill required fields", contract)
        blocks = re.findall(r"```json\n([\s\S]*?)\n```", contract)
        self.assertEqual(len(blocks), 4)
        for block in blocks:
            payload = json.loads(block)
            report = ingest_candidate_batch(payload, workspace_root=Path("."), apply=False)
            self.assertEqual(report["status"], "validated", report)

    def test_scalar_context_requirements_coerces_while_strict_gates_still_block(self) -> None:
        skill = {
            "skill_id": "tdd-verified-loop",
            "description": (
                "Write failing unit tests ahead of implementation and confirm green runs."
            ),
            "file_path": "",
            "is_core": False,
            "purpose": "Keep changes anchored to verifiable failing-then-passing tests.",
            "context_requirements": "Read only the projected task slice and targeted test file.",
            "exit_condition": "Targeted tests pass after implementation with zero regressions.",
            "applies_to_harnesses": "dev",
            "status": "planned",
            "steps": "build",
        }
        report = ingest_candidate_batch({"skills": [skill]}, workspace_root=Path("."), apply=False)
        self.assertEqual(report["status"], "validated", report)
        self.assertEqual(report["accepted_ids"], ["tdd-verified-loop"])
        sanitized = sanitize_candidate_entry("skills", skill)
        self.assertTrue(sanitized["safe"])
        accepted = sanitized["sanitized_entry"]
        assert isinstance(accepted, dict)
        self.assertIsNone(accepted["file_path"])
        self.assertEqual(
            accepted["context_requirements"],
            ["Read only the projected task slice and targeted test file."],
        )
        self.assertEqual(accepted["steps"], ["build"])

        blank = {**skill, "skill_id": "tdd-blank-reqs", "context_requirements": "   "}
        blocked = ingest_candidate_batch({"skills": [blank]}, workspace_root=Path("."), apply=False)
        self.assertEqual(blocked["status"], "blocked")


class MixedHopperTriageTests(unittest.TestCase):
    def test_heading_3_stays_inside_parent_card_and_outbound_routes_deterministically(self) -> None:
        doc = {
            "body": {
                "content": [
                    _heading_block("HEADING_2", "ARTIFACT INTAKE: art-001-sweep"),
                    _heading_block("HEADING_3", "Deliverable"),
                    _para_block("Export one public multi-model benchmark scorecard."),
                    _heading_block("HEADING_2", "mod-muse-glimmer-15-30b"),
                    _para_block("Evaluate local model candidate for strict JSON adherence."),
                    _heading_block("HEADING_2", "Standalone CLI Utility"),
                    _para_block("Lane: outbound_product for external repo storefront."),
                ]
            }
        }
        plain = document_plain_text(doc)
        self.assertIn("### Deliverable", plain)
        items = items_from_hopper_text(plain, "hopper-doc")
        self.assertEqual(len(items), 3)
        self.assertIn("### Deliverable", items[0].raw_text)

        llm_calls: list[str] = []

        def fake_complete(_slot: str, prompt: str, _stage: str) -> str:
            llm_calls.append(prompt)
            return json.dumps(
                {
                    "bucket": "mprovenai_catalog",
                    "rationale": "Candidate model evaluation fits catalogs/models.",
                }
            )

        art_res = classify_item(items[0], ("slot_a",), fake_complete, "")
        self.assertEqual(art_res["bucket"], "external_ideas")
        self.assertEqual(art_res["pipeline_lane"], "outbound_artifact")
        self.assertEqual(art_res["slot_id"], "deterministic")
        self.assertEqual(
            stamp_label(art_res["bucket"], "", art_res["pipeline_lane"]),
            "[Triage: outbound-artifact]",
        )

        prod_res = classify_item(items[2], ("slot_a",), fake_complete, "")
        self.assertEqual(prod_res["bucket"], "external_ideas")
        self.assertEqual(prod_res["pipeline_lane"], "outbound_product")
        self.assertEqual(
            stamp_label(prod_res["bucket"], "", prod_res["pipeline_lane"]),
            "[Triage: outbound-product]",
        )

        self.assertEqual(len(llm_calls), 0)
        mod_res = classify_item(items[1], ("slot_a",), fake_complete, "")
        self.assertEqual(mod_res["bucket"], "mprovenai_catalog")
        self.assertEqual(mod_res["pipeline_lane"], "inbound_core")
        self.assertEqual(len(llm_calls), 1)


class LocalRuntimeAndThinkingTokenTests(unittest.TestCase):
    def test_vendor_neutral_local_env_overrides_endpoint_and_model(self) -> None:
        models_cat = {
            "models": [
                {
                    "model_id": "local_gpu_default",
                    "provider": "local_gpu",
                    "adapter_type": "ollama",
                    "endpoint_url": "http://localhost:11434/v1",
                    "upstream_model": None,
                    "api_path": "/v1/chat/completions",
                    "health_paths": ["/v1/models", "/models"],
                    "privacy_tier": "local_only",
                    "status": "planned",
                }
            ]
        }
        seen: list[str] = []

        def fake_probe(
            url: str, _headers: Mapping[str, str], _timeout: int
        ) -> HttpTransportResponse:
            seen.append(url)
            return HttpTransportResponse(
                status_code=200,
                body=json.dumps({"data": [{"id": "synth-local-1.5"}]}),
                headers={},
                latency_ms=4,
            )

        env_map = {
            "MPROVENAI_LOCAL_ENDPOINT": "http://localhost:8080/v1",
            "MPROVENAI_LOCAL_MODEL": "synth-local-1.5",
        }
        disc = discover_local_runtime_models(
            models_cat,
            onboarding_profiles={"profiles": []},
            probe_transport=fake_probe,
            env_getter=env_map.get,
        )
        self.assertTrue(disc["any_reachable"])
        self.assertTrue(seen[0].startswith("http://localhost:8080/v1"))
        self.assertEqual(disc["discovered_models"], ["synth-local-1.5"])

        with patch.dict(os.environ, env_map, clear=False):
            resolved = resolve_model_slot_profile(
                models_cat, "local_gpu_default", onboarding_profiles={"profiles": []}
            )
        self.assertEqual(resolved["endpoint_url"], "http://localhost:8080/v1")
        self.assertEqual(resolved["upstream_model"], "synth-local-1.5")

    def test_think_tags_strip_for_json_and_report_thinking_tokens(self) -> None:
        body = json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "content": (
                                "<think>Checking strict JSON keys carefully.</think>\n"
                                '{"status":"ok"}'
                            ),
                        }
                    }
                ],
                "usage": {
                    "prompt_tokens": 50,
                    "completion_tokens": 30,
                    "completion_tokens_details": {"reasoning_tokens": 18},
                },
            }
        )
        text, parsed, in_tok, out_tok, err = _decode_check_response(body, expect_json=True)
        self.assertIsNone(err)
        self.assertEqual(parsed, {"status": "ok"})
        self.assertEqual((in_tok, out_tok), (50, 30))
        self.assertNotIn("<think>", text)
        self.assertEqual(_decode_thinking_tokens(body), 18)


class EvalFoundationSplitAndTaxonomyTests(unittest.TestCase):
    def test_frozen_held_out_split_ratio_grading_and_taxonomy(self) -> None:
        catalog = load_eval_benchmarks()
        dev_cases = benchmark_sweep_cases(catalog, split="dev")
        held_out = benchmark_sweep_cases(catalog, split="held_out")
        self.assertGreaterEqual(len(dev_cases), 1)
        self.assertGreaterEqual(len(held_out), 1)
        self.assertEqual(len(dev_cases) + len(held_out), len(catalog["cases"]))

        by_id = {c["case_id"]: c for c in held_out}
        self.assertTrue(
            grade_benchmark_response(
                by_id["held_out_step_decision_keys"],
                '{"phase":"REVIEW","handoff_summary":"Done.","next_step":"DONE"}',
            )["passed"]
        )
        self.assertTrue(
            grade_benchmark_response(
                by_id["held_out_claim_receipt"],
                "Updated adapters/ingest_parts/normalize.py symbol "
                "normalize_candidate_entry; tests pending.",
            )["passed"]
        )
        self.assertTrue(
            grade_benchmark_response(
                by_id["held_out_surgical_normalize"],
                "def normalize_tag(raw):\n    return raw.strip().lower()\n",
            )["passed"]
        )

        runs = [
            {
                "slot_id": "slot_a",
                "case_id": "c1",
                "split": "dev",
                "status": "ok",
                "agreement_status": "agreed",
                "verdict_valid": True,
                "benchmark_passed": True,
                "latency_ms": 100,
                "input_tokens": 20,
                "output_tokens": 10,
                "thinking_tokens": 12,
                "estimated_cost_usd": 0.002,
            },
            {
                "slot_id": "slot_a",
                "case_id": "c2",
                "split": "held_out",
                "status": "blocked",
                "agreement_status": "disagreement_flagged",
                "verdict_valid": True,
                "benchmark_passed": False,
                "failed_checks": ["step_decision_required_keys"],
                "latency_ms": 120,
                "input_tokens": 20,
                "output_tokens": 15,
                "thinking_tokens": 24,
                "estimated_cost_usd": 0.002,
            },
        ]
        summary = summarize_sweep_results(runs)
        self.assertEqual(summary["failure_taxonomy"], {"rubric:step_decision_required_keys": 1})
        self.assertEqual(summary["by_slot"]["slot_a"]["cost_per_verified_success_usd"], 0.004)
        self.assertEqual(summary["by_slot"]["slot_a"]["avg_thinking_tokens"], 18.0)

        bench = build_benchmark_summary(runs)
        assert bench is not None
        self.assertEqual(bench["dev_pass_rate"], 1.0)
        self.assertEqual(bench["held_out_pass_rate"], 0.0)
        cmp_res = compare_eval_baseline(bench, {"pass_rate": 0.5, "held_out_pass_rate": 1.0})
        self.assertEqual(cmp_res["baseline_status"], "regressed")
        self.assertTrue(any("held_out" in msg for msg in cmp_res["regressions"]))


if __name__ == "__main__":
    unittest.main()
