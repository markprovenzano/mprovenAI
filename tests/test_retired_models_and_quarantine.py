"""Unit tests for retired models catalog, dead-model quarantine, and doctor paused summaries."""

from __future__ import annotations

import json
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.cli import build_unified_cli_parser, doctor_argv
from adapters.eval_parts.cli import build_eval_sweep_arg_parser
from adapters.eval_parts.digest import build_routing_feedback_snapshot, summarize_sweep_results
from adapters.eval_parts.metrics import extract_run_metric
from adapters.eval_parts.runner import discover_sweep_slots
from adapters.ingest_parts.pipeline import ingest_candidate_batch
from adapters.model_check_parts.doctor_summary import format_doctor_summary
from adapters.model_check_parts.feedback_routing import rank_candidates_with_feedback
from adapters.onboarding_parts.model_health import _replacement_ids, _retired_upstreams_for_provider
from adapters.quota_parts.slot_faults import pressure_scope
from adapters.transport import classify_http_status_error

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.gates import negative_framing_detector
from mprovenAI.harness.validate import load_schema, validate_payload

_SEC = {"adapters": [{"id": "local_env", "status": "active", "preference_rank": 1}]}


class RetiredCatalogQuarantineAndDoctorSummaryTests(unittest.TestCase):
    """Retired tombstones, 404/410 quarantine, sweep skipping, and paused-slot doctor summary."""

    def test_retired_models_catalog_blocks_rediscovery_and_suggestions(self) -> None:
        retired, err = load_catalog_payload(Path("catalogs/models_retired.json"))
        self.assertIsNone(err)
        assert isinstance(retired, Mapping)
        schema = load_schema(Path("catalogs/schemas/models_retired.json"))
        self.assertEqual(validate_payload(retired, schema), [])
        by_slot = {row["slot_id"]: row for row in retired["retired_models"]}
        self.assertIn("cloud_nvidia_nim_ultra", by_slot)
        self.assertEqual(by_slot["cloud_nvidia_nim_ultra"]["provider"], "nvidia_nim")

        active_models, m_err = load_catalog_payload(Path("catalogs/models.json"))
        self.assertIsNone(m_err)
        assert isinstance(active_models, Mapping)
        active_ids = {m["model_id"] for m in active_models["models"]}
        self.assertNotIn("cloud_nvidia_nim_ultra", active_ids)

        resubmit = {
            "models": [
                {
                    "model_id": "cloud_nvidia_nim_ultra",
                    "provider": "nvidia_nim",
                    "adapter_type": "openai_compatible",
                    "endpoint_url": "https://integrate.api.nvidia.com/v1",
                    "upstream_model": "nvidia/nemotron-3-ultra-550b-a55b",
                    "fallback_chain": [],
                    "context_window": 128000,
                    "max_output_tokens": 8192,
                    "supports_structured_outputs": True,
                    "supports_tool_calling": True,
                    "supports_vision": False,
                    "reasoning_effort": "high",
                    "cost_per_1m_input": 0.0,
                    "cost_per_1m_output": 0.0,
                    "tier": "reasoning",
                    "rpm_limit": 20,
                    "tpm_limit": 200000,
                    "temperature": 0.0,
                    "top_p": 1.0,
                    "stop_sequences": [],
                    "timeout_seconds": 120,
                    "status": "planned",
                    "description": "Retired candidate resubmission check.",
                }
            ]
        }
        ingest_report = ingest_candidate_batch(resubmit, workspace_root=Path("."), apply=False)
        self.assertEqual(ingest_report["status"], "blocked")

        retired_up = _retired_upstreams_for_provider(Path("."), "nvidia_nim")
        retired_doc = json.loads(Path("catalogs/models_retired.json").read_text(encoding="utf-8"))
        expected_retired = next(
            row["upstream_model"]
            for row in retired_doc["retired_models"]
            if row.get("provider") == "nvidia_nim"
        )
        self.assertIn(expected_retired, retired_up)
        synth_candidate = "synth-provider/candidate-model-v1"
        repl = _replacement_ids(
            {"upstream_model": "old-id"},
            [expected_retired, synth_candidate],
            retired_up,
        )
        self.assertEqual(repl, [synth_candidate])

    def test_transient_vs_dead_model_quarantine_and_sweep_skip(self) -> None:
        e404 = classify_http_status_error(404, model_id="dead_slot", safe_detail="model not found")
        e410 = classify_http_status_error(410, model_id="dead_slot", safe_detail="gone")
        e429 = classify_http_status_error(429, model_id="busy_slot", safe_detail="rate limit")
        e503 = classify_http_status_error(503, model_id="temp_slot", safe_detail="unavailable")
        self.assertFalse(e404.retryable)
        self.assertFalse(e410.retryable)
        self.assertTrue(e429.retryable)
        self.assertTrue(e503.retryable)
        self.assertIsNone(pressure_scope(404, "model_unavailable"))
        self.assertEqual(pressure_scope(429, "rate_limit_exceeded"), "shared")
        self.assertEqual(pressure_scope(503, "model_unavailable"), "slot")

        job_dead = {
            "pass_index": 1,
            "tested_role": "drafter",
            "slot_id": "dead_slot",
            "checker_slot_id": "ok_slot",
            "case": {"case_id": "c1"},
        }
        rep_dead = {
            "status": "blocked",
            "agreement_status": "blocked",
            "drafter": {
                "model_id": "dead_slot",
                "status": "error",
                "error": {
                    "status_code": 404,
                    "failure_id": "model_unavailable",
                    "detail": "model not found",
                },
            },
            "mismatch_checker": None,
            "gates": {"passed": True, "failure_ids": []},
            "rl_trajectory_record": {"reward_signal": -1.0},
        }
        job_503 = {**job_dead, "slot_id": "temp_slot"}
        rep_503 = {
            **rep_dead,
            "drafter": {
                "model_id": "temp_slot",
                "status": "error",
                "error": {
                    "status_code": 503,
                    "failure_id": "model_unavailable",
                    "detail": "upstream busy",
                },
            },
        }
        m_dead = extract_run_metric(job_dead, rep_dead)
        m_503 = extract_run_metric(job_503, rep_503)
        self.assertTrue(m_dead["dead_model"])
        self.assertFalse(m_503["dead_model"])
        self.assertTrue(m_503["transient_error"])

        fb = build_routing_feedback_snapshot(summarize_sweep_results([m_dead, m_503]))
        self.assertIn("dead_slot", fb["quarantined_slots"])
        self.assertNotIn("temp_slot", fb["quarantined_slots"])
        self.assertTrue(fb["slot_outcomes"]["dead_slot"]["quarantined"])
        self.assertEqual(fb["slot_outcomes"]["dead_slot"]["routing_weight"], 0.0)
        self.assertEqual(fb["slot_outcomes"]["dead_slot"]["health_status"], "quarantined")
        self.assertNotEqual(fb["slot_outcomes"]["temp_slot"]["health_status"], "quarantined")

        self.assertEqual(rank_candidates_with_feedback(["dead_slot", "ok_slot"], fb), ["ok_slot"])

        cli_args = build_eval_sweep_arg_parser().parse_args(["--probe-quarantined"])
        self.assertTrue(cli_args.probe_quarantined)
        fake_models = {
            "models": [
                {"model_id": "dead_slot", "status": "planned"},
                {"model_id": "ok_slot", "status": "planned"},
            ]
        }

        def fake_doc(*_a: Any, **_k: Any) -> dict[str, Any]:
            return {
                "status": "ready_cloud_only",
                "ready_local_slots": [],
                "ready_cloud_slots": ["dead_slot", "ok_slot"],
                "paused_slots": [],
                "slot_diagnostics": [],
            }

        d_skip = discover_sweep_slots(
            "all",
            models_catalog=fake_models,
            secrets_catalog=_SEC,
            doctor_runner=fake_doc,
            routing_feedback=fb,
        )
        d_probe = discover_sweep_slots(
            "all",
            models_catalog=fake_models,
            secrets_catalog=_SEC,
            doctor_runner=fake_doc,
            routing_feedback=fb,
            probe_quarantined=True,
        )
        self.assertEqual(d_skip["selected_slots"], ["ok_slot"])
        self.assertEqual(d_skip["quarantined_slots"], ["dead_slot"])
        self.assertEqual(d_probe["selected_slots"], ["dead_slot", "ok_slot"])

    def test_doctor_paused_summary_upstream_model_and_show_paused_flag(self) -> None:
        args = build_unified_cli_parser().parse_args(["doctor", "--show-paused"])
        self.assertIn("--show-paused", doctor_argv(args))
        report = {
            "status": "ready_local_and_cloud",
            "default_secret_backend": "bitwarden",
            "ready_local_slots": ["local_gpu_default"],
            "discovered_local_models": ["synth-local:latest"],
            "ready_cloud_slots": ["cloud_groq_fast"],
            "paused_slots": ["cloud_mistral_free", "local_cpu_fast"],
            "paused_slot_details": [
                {
                    "model_id": "cloud_mistral_free",
                    "upstream_model": "mistral-small-latest",
                    "status_reason": "billing_disabled",
                },
                {
                    "model_id": "local_cpu_fast",
                    "upstream_model": "synth-small:8b",
                    "status_reason": "cold_start_reserve",
                },
            ],
            "slot_diagnostics": [
                {
                    "model_id": "local_gpu_default",
                    "upstream_model": "synth-local:latest",
                    "health_status": "healthy",
                    "reason": "local reachable",
                },
                {
                    "model_id": "cloud_groq_fast",
                    "upstream_model": "synth-cloud-120b",
                    "health_status": "healthy",
                    "reason": "ready",
                },
                {
                    "model_id": "local_vllm_high_throughput",
                    "health_status": "unavailable",
                    "status_reason": "cold_start_reserve",
                    "reason": "local offline (cold_start_reserve)",
                },
            ],
            "next_steps": [],
        }
        compact = format_doctor_summary(report)
        self.assertIn("local_gpu_default (synth-local:latest)", compact)
        self.assertIn("cloud_groq_fast (synth-cloud-120b)", compact)
        self.assertIn(
            "Paused slots: 2 (billing_disabled: 1, cold_start_reserve: 1)"
            " — pass --show-paused for details",
            compact,
        )
        self.assertIn("Slots needing attention: none", compact)
        self.assertNotIn("Next steps:", compact)

        expanded = format_doctor_summary(report, show_paused=True)
        self.assertIn("cloud_mistral_free (mistral-small-latest) [billing_disabled]", expanded)
        self.assertIn("local_cpu_fast (synth-small:8b) [cold_start_reserve]", expanded)
        self.assertEqual(negative_framing_detector(compact + "\n" + expanded), [])


if __name__ == "__main__":
    unittest.main()
