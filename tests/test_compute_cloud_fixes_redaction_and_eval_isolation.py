"""Synthetic tests for live compute-cloud, redaction, modality, and eval-isolation fixes."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from adapters.eval_parts.execution.modality import (
    LIFECYCLE_DEFERRED_MODALITY,
    classify_model_lifecycle_state,
    classify_model_modality,
    collect_deferred_modality_models,
)
from adapters.eval_parts.execution.slow_lane import (
    record_slot_timeout_cooldown,
    timeout_cooldown_key,
)
from adapters.eval_parts.faults.infra_faults import build_timeout_metric, check_job_pool_cooldown
from adapters.eval_parts.scoring.digest import (
    build_routing_feedback_snapshot,
    format_actionable_scoreboard,
    summarize_sweep_results,
)
from adapters.eval_parts.scoring.metrics import extract_run_metric, trajectory_to_run_record
from adapters.quota_parts.admission import TelemetryAdmissionController
from adapters.quota_parts.compute_cloud_bench import (
    build_provider_model_bench,
    format_compute_cloud_bench,
)
from adapters.quota_parts.governor import QuotaGovernor
from adapters.quota_parts.policy import AimdPolicy
from adapters.transport_parts.status import classify_http_status_error, extract_http_error_detail

from mprovenAI.harness.gates import negative_framing_detector
from mprovenAI.harness.policy.redaction import (
    redact_payload_values,
    redact_secret_text,
    verify_telemetry_redaction,
)


def _slot(slot_id: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "model_id": slot_id,
        "provider": "synth-prov-alpha",
        "adapter_type": "openai_compatible",
        "endpoint_url": "https://synth-alpha.invalid/v1",
        "upstream_model": "synth-org/synth-alpha-7b",
        "secret_ref": "secret://local_env/workspace/synth_key_a",
        "privacy_tier": "cloud_zero_retention",
        "rpm_limit": 30,
        "status": "planned",
        "quota_pool_key": f"synth-pool-{slot_id}",
    }
    base.update(overrides)
    return base


class _SynthClock:
    def __init__(self, now: float = 1_900_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class TestComputeCloudFixesRedactionAndEvalIsolation(unittest.TestCase):
    """Verify all six compute-cloud, import, cooldown, modality, redaction, and reward fixes."""

    def test_bench_ready_planned_slots_cross_host_and_standby_status(self) -> None:
        local_ready = _slot(
            "synth-local-ready",
            provider="local_gpu",
            adapter_type="ollama",
            endpoint_url="http://127.0.0.1:11434/v1",
            upstream_model=None,
            secret_ref=None,
            privacy_tier="local_only",
            status="planned",
        )
        cloud_ready = _slot(
            "synth-cloud-ready",
            provider="synth-prov-cloud",
            endpoint_url="https://synth-cloud.invalid/v1",
            upstream_model="cloud/synth-shared-14b-instruct",
            status="planned",
        )
        active_standby = _slot(
            "synth-active-standby",
            provider="synth-prov-standby",
            endpoint_url="https://synth-standby.invalid/v1",
            upstream_model="synth/synth-standby-7b",
            status="active",
        )
        active_cooling = _slot(
            "synth-active-cooling",
            provider="synth-prov-cool",
            endpoint_url="https://synth-cool.invalid/v1",
            upstream_model="synth/synth-cool-7b",
            status="active",
        )
        template_slot = _slot(
            "synth-litellm-placeholder",
            provider="litellm",
            adapter_type="litellm",
            endpoint_url=None,
            upstream_model=None,
            status="planned",
        )
        paused_slot = _slot(
            "synth-paused",
            provider="synth-prov-paused",
            status="paused",
        )
        now = 1_900_000_000.0
        bench = build_provider_model_bench(
            models_catalog={
                "models": [
                    local_ready,
                    cloud_ready,
                    active_standby,
                    active_cooling,
                    template_slot,
                    paused_slot,
                ]
            },
            feedback={
                "slot_outcomes": {
                    "synth-local-ready": {"pass_rate": 0.92, "sample_count": 5},
                    "synth-cloud-ready": {"pass_rate": 0.9, "sample_count": 4},
                }
            },
            quota_state={
                "pools": [
                    {"pool_key": "synth-pool-synth-active-cooling", "cooldown_until": now + 60.0}
                ]
            },
            provider_cache_path=Path("ledger/absent_synth_provider_cache.json"),
            warehouse_path=Path("ledger/absent_synth_warehouse.sqlite"),
            ready_local_slots=["synth-local-ready"],
            ready_cloud_slots=["synth-cloud-ready"],
            resolved_local_models={"synth-local-ready": "synth-shared-14b"},
            now=now,
        )
        self.assertIn("local_gpu", bench["providers"])
        self.assertIn("synth-prov-cloud", bench["providers"])
        self.assertIn("synth-prov-standby", bench["providers"])
        self.assertIn("synth-prov-cool", bench["providers"])
        self.assertNotIn("litellm", bench["providers"])
        self.assertNotIn("synth-prov-paused", bench["providers"])
        self.assertEqual(bench["ready_pools"], ["local_gpu", "synth-prov-cloud"])
        self.assertTrue(bench["cross_host_lineages"])
        prose = format_compute_cloud_bench(bench)
        self.assertIn("synth-prov-standby: standby, headroom 1.00", prose)
        self.assertIn("synth-prov-cool: cooling, headroom 0.00", prose)
        self.assertNotIn("cooling, headroom 1.00", prose)
        self.assertIn("Cross-host failover lineages:", prose)
        self.assertEqual(negative_framing_detector(prose), [])

        standalone = build_provider_model_bench(
            models_catalog={
                "models": [
                    cloud_ready,
                    template_slot,
                    _slot(
                        "local_openai_compatible_workstation",
                        provider="local_gpu",
                        endpoint_url="http://localhost:1234/v1",
                        upstream_model="synth/workstation-7b",
                        status="planned",
                    ),
                    _slot(
                        "synth-generic-cloud",
                        provider="openai_compatible_cloud",
                        endpoint_url="https://synth-gen.invalid/v1",
                        upstream_model="synth/gen-7b",
                        status="planned",
                    ),
                ]
            },
            feedback={"slot_outcomes": {}},
            quota_state={"pools": []},
            provider_cache_path=Path("ledger/absent_synth_provider_cache.json"),
            warehouse_path=Path("ledger/absent_synth_warehouse.sqlite"),
        )
        self.assertIn("synth-prov-cloud", standalone["providers"])
        self.assertNotIn("litellm", standalone["providers"])
        self.assertNotIn("openai_compatible_cloud", standalone["providers"])
        self.assertNotIn("local_gpu", standalone["providers"])

    def test_fresh_subprocess_imports_have_no_cycle_and_no_unittest(self) -> None:
        modules = (
            "adapters.quota_parts.compute_cloud",
            "adapters.quota_parts.compute_cloud_bench",
            "adapters.quota_parts.compute_cloud_rank",
            "adapters.quota_parts.compute_cloud_headroom",
            "adapters.quota_parts.compute_cloud_signals",
            "adapters.quota_parts.compute_cloud_scoring",
            "mprovenAI.harness.loop.task_graph",
            "mprovenAI.harness.loop.task_graph_exec",
        )
        env = dict(os.environ)
        src_path = str(Path("src").resolve())
        env["PYTHONPATH"] = (
            f"{src_path}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_path
        )
        env["PYTHONUTF8"] = "1"
        for module_name in modules:
            code = (
                f"import importlib, sys; importlib.import_module({module_name!r}); "
                "assert 'unittest' not in sys.modules, 'unittest leaked into sys.modules'"
            )
            proc = subprocess.run(
                [sys.executable, "-c", code],
                capture_output=True,
                text=True,
                check=False,
                env=env,
                timeout=30,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Fresh import of {module_name} failed: {proc.stderr or proc.stdout}",
            )

    def test_variant_scoped_timeout_cooldown_isolates_base_and_sibling_variants(self) -> None:
        clock = _SynthClock()
        policy = AimdPolicy(1, 0.5, 1, 4, 30, ("retry-after", "x-ratelimit-*"))
        base_slot = _slot(
            "synth-slot-shared",
            endpoint_url="https://synth-shared.invalid/v1",
            upstream_model="synth/base-chat",
        )
        self.assertEqual(
            timeout_cooldown_key(
                "synth-slot-shared", "synth/slow-exp", base_upstream_model="synth/base-chat"
            ),
            "synth-slot-shared@synth/slow-exp",
        )
        self.assertEqual(
            timeout_cooldown_key(
                "synth-slot-shared", "synth/base-chat", base_upstream_model="synth/base-chat"
            ),
            "synth-slot-shared",
        )
        with tempfile.TemporaryDirectory() as tmp:
            gov = QuotaGovernor(policy, state_path=Path(tmp) / "quota.json", clock=clock)
            ctrl = TelemetryAdmissionController(governor=gov, clock=clock)
            ctx: dict[str, Any] = {
                "local_slot_set": set(),
                "models_catalog": {"models": [base_slot]},
                "quota_governor": gov,
                "admission_controller": ctrl,
                "cooldown_skip_threshold_seconds": 5.0,
            }
            ctrl.rolling.seed_slot_baseline("synth-slot-shared@synth/slow-exp", 12_000)
            first_backoff = record_slot_timeout_cooldown(
                "synth-slot-shared", {"upstream_model": "synth/slow-exp"}, ctx
            )
            self.assertEqual(first_backoff, 0.0)
            self.assertTrue(ctrl.admit(base_slot, upstream_model="synth/slow-exp").admitted)
            second_backoff = record_slot_timeout_cooldown(
                "synth-slot-shared", {"upstream_model": "synth/slow-exp"}, ctx
            )
            self.assertGreater(second_backoff, 5.0)
            slow_dec = ctrl.admit(base_slot, upstream_model="synth/slow-exp")
            base_dec = ctrl.admit(base_slot, upstream_model="synth/base-chat")
            sibling_dec = ctrl.admit(base_slot, upstream_model="synth/fast-exp")
            self.assertFalse(slow_dec.admitted)
            self.assertEqual(slow_dec.reason, "slot_timeout_cooling")
            self.assertTrue(base_dec.admitted)
            self.assertTrue(sibling_dec.admitted)

            base_job = {
                "pass_index": 1,
                "slot_id": "synth-slot-shared",
                "display_slot_id": "synth-slot-shared",
                "checker_slot_id": "synth-checker",
                "case": {"case_id": "synth-c1", "step_name": "synth_s1"},
            }
            slow_job = {**base_job, "upstream_model_override": "synth/slow-exp"}
            sib_job = {**base_job, "upstream_model_override": "synth/fast-exp"}
            self.assertIsNone(check_job_pool_cooldown(base_job, "synth-slot-shared", None, ctx))
            self.assertIsNone(
                check_job_pool_cooldown(
                    sib_job, "synth-slot-shared", {"upstream_model": "synth/fast-exp"}, ctx
                )
            )
            slow_skip = check_job_pool_cooldown(
                slow_job, "synth-slot-shared", {"upstream_model": "synth/slow-exp"}, ctx
            )
            assert slow_skip is not None
            self.assertEqual(slow_skip["failure_reason"], "skipped_slot_timeout_cooling")

    def test_document_parser_and_translation_models_park_as_deferred_modalities(self) -> None:
        self.assertEqual(
            classify_model_modality("synth/parse-v5.1", "synth-prov"), "document_parsing"
        )
        self.assertEqual(
            classify_model_modality("synth/doc-parse-v2", "synth-prov"), "document_parsing"
        )
        self.assertEqual(
            classify_model_modality("synth/riva-translate-4b", "synth-prov"), "translation"
        )
        self.assertEqual(classify_model_modality("synth/chat-7b-instruct", "synth-prov"), "chat")

        parse_state = classify_model_lifecycle_state("synth/parse-v5.1", "synth-prov")
        self.assertEqual(parse_state["lifecycle_state"], LIFECYCLE_DEFERRED_MODALITY)
        self.assertEqual(parse_state["required_harness"], "document_parsing_eval")

        trans_state = classify_model_lifecycle_state("synth/riva-translate-1.6b", "synth-prov")
        self.assertEqual(trans_state["lifecycle_state"], LIFECYCLE_DEFERRED_MODALITY)
        self.assertEqual(trans_state["required_harness"], "translation_eval")

        holding = collect_deferred_modality_models(
            {
                "synth-prov": [
                    "synth/parse-v5.1",
                    "synth/riva-translate-4b",
                    "synth/chat-7b-instruct",
                ]
            }
        )
        self.assertEqual(holding["count"], 2)
        self.assertEqual(holding["by_modality"], {"document_parsing": 1, "translation": 1})
        self.assertFalse(holding["catalogs_mutated"])

    def test_provider_org_id_redaction_across_http_runtime_scoreboard_and_feedback(self) -> None:
        synth_org_id = "".join(["org_", "a" * 24])
        raw_body = (
            f'{{"error": {{"message": "Rate limit exceeded for organization {synth_org_id}"}}}}'
        )
        detail = extract_http_error_detail(raw_body)
        self.assertNotIn(synth_org_id, detail)
        self.assertIn("[REDACTED_ORG_ID]", detail)

        err = classify_http_status_error(
            429,
            model_id="synth-slot-rl",
            safe_detail=raw_body,
            retry_after_seconds=12,
            quota_source="provider_header",
        )
        self.assertNotIn(synth_org_id, str(err))
        self.assertIn("[REDACTED_ORG_ID]", str(err))

        self.assertNotIn(synth_org_id, redact_secret_text(f"org={synth_org_id}"))
        self.assertIn("secret:provider_org_id", verify_telemetry_redaction({"msg": synth_org_id}))
        redacted_payload = redact_payload_values({"detail": f"429 for {synth_org_id}"})
        self.assertNotIn(synth_org_id, redacted_payload["detail"])

        run_row = {
            "slot_id": "synth-slot-rl",
            "case_id": "synth-case-1",
            "status": "blocked",
            "agreement_status": "blocked",
            "verdict_valid": False,
            "fault_owner": "drafter",
            "rate_limited": True,
            "failure_reason": "rate_limit_exceeded",
            "last_http_status": 429,
            "last_error_reason": f"Rate limit for {synth_org_id}",
            "reward_signal": None,
        }
        summary = summarize_sweep_results([run_row])
        card = format_actionable_scoreboard(
            {"elapsed_ms": 50, "runs": [run_row], "summary": summary}
        )
        snapshot = build_routing_feedback_snapshot(summary)
        self.assertNotIn(synth_org_id, card)
        self.assertNotIn(synth_org_id, str(snapshot))

    def test_infra_fault_runs_keep_neutral_reward_and_preserve_passing_average(self) -> None:
        job = {
            "pass_index": 1,
            "tested_role": "drafter",
            "slot_id": "synth-slot-pass",
            "display_slot_id": "synth-slot-pass",
            "checker_slot_id": "synth-checker",
            "case": {"case_id": "synth-case-1", "step_name": "synth_step"},
        }
        ok_report = {
            "status": "ok",
            "agreement_status": "agreed",
            "drafter": {"status": "ok", "latency_ms": 400, "input_tokens": 50, "output_tokens": 30},
            "mismatch_checker": {
                "status": "ok",
                "parsed_json": {
                    "verdict": "approved",
                    "confidence": 0.95,
                    "mismatches": [],
                    "unverified_claims": [],
                    "scope_violations": [],
                    "blocking_gate_ids": [],
                    "plain_english_summary": "Verified clean response.",
                },
            },
            "gates": {"passed": True},
            "rl_trajectory_record": {"reward_signal": 1.0, "failure_ids": []},
        }
        rl_report = {
            "status": "error",
            "agreement_status": "blocked",
            "drafter": {
                "status": "error",
                "latency_ms": 120,
                "error": {"failure_id": "rate_limit_exceeded", "status_code": 429},
            },
            "mismatch_checker": {},
            "gates": {"passed": False},
            "rl_trajectory_record": {"reward_signal": -1.0, "failure_ids": ["rate_limit_exceeded"]},
        }
        m_ok = extract_run_metric(job, ok_report)
        m_rl = extract_run_metric(job, rl_report)
        m_to = build_timeout_metric(job, 15000)
        m_unreach = trajectory_to_run_record(
            {
                "selected_model_id": "synth-slot-pass",
                "step_name": "synth_step",
                "status": "blocked",
                "failure_ids": ["endpoint_unreachable"],
                "reward_signal": -1.0,
            }
        )
        self.assertEqual(m_ok["reward_signal"], 1.0)
        self.assertIsNone(m_rl["reward_signal"])
        self.assertIsNone(m_to["reward_signal"])
        self.assertIsNone(m_unreach["reward_signal"])

        summary = summarize_sweep_results([m_ok, m_rl, m_to, m_unreach])
        slot_stats = summary["by_slot"]["synth-slot-pass"]
        self.assertEqual(slot_stats["pass_rate"], 1.0)
        self.assertEqual(slot_stats["avg_reward"], 1.0)
        card = format_actionable_scoreboard(
            {"elapsed_ms": 200, "runs": [m_ok, m_rl, m_to, m_unreach], "summary": summary}
        )
        self.assertIn("+1.00", card)


if __name__ == "__main__":
    unittest.main()
