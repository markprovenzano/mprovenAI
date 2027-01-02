"""Synthetic regression tests for dynamic timeout adaptation, billing isolation, and 5xx rewards."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from adapters.budget import CycleBudgetConfig, CycleBudgetTracker
from adapters.contracts import ModelInvocationRequest
from adapters.eval_parts.execution.admission_gate import resolve_sweep_admission_controller
from adapters.eval_parts.execution.modality import (
    LIFECYCLE_DEFERRED_MODALITY,
    classify_model_lifecycle_state,
    classify_model_modality,
    collect_deferred_modality_models,
)
from adapters.eval_parts.execution.runtime_policy import EvalRuntimePolicy
from adapters.eval_parts.execution.slow_lane import (
    SlowLaneGate,
    effective_job_timeout_seconds,
    record_slot_timeout_cooldown,
)
from adapters.eval_parts.faults.infra_faults import is_neutral_reward_metric
from adapters.eval_parts.scoring.digest import summarize_sweep_results
from adapters.eval_parts.scoring.metrics import extract_run_metric, trajectory_to_run_record
from adapters.quota_parts.admission import TelemetryAdmissionController
from adapters.quota_parts.admission_policy import AdmissionPolicy, is_billing_exhaustion_error
from adapters.quota_parts.governor import QuotaGovernor
from adapters.quota_parts.integration import execute_governed_http
from adapters.quota_parts.policy import AimdPolicy
from adapters.quota_parts.rolling_window import (
    RollingOutcomeWindow,
    compute_dynamic_timeout_backoff_seconds,
)
from adapters.quota_parts.slot_faults import pressure_scope
from adapters.transport_parts.constants import HttpTransportResponse
from adapters.transport_parts.status import classify_http_status_error

from mprovenAI.harness.gates import negative_framing_detector


class _SynthClock:
    def __init__(self, start: float = 10_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now


def _synth_slot(slot_id: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "model_id": slot_id,
        "provider": "synth_provider",
        "adapter_type": "openai_compatible",
        "endpoint_url": "https://synth-provider.invalid/v1",
        "upstream_model": "synth-org/synth-base-chat",
        "secret_ref": "secret://local_env/workspace/synth_key",
        "privacy_tier": "cloud_zero_retention",
        "latency_p95_ms": 950,
        "timeout_seconds": 30,
        "rpm_limit": 30,
        "tpm_limit": 100_000,
        "status": "active",
        "quota_pool_key": "synth_provider:shared_pool",
    }
    base.update(overrides)
    return base


class TestDynamicTimeoutBackoffAndVariantQuotaIsolation(unittest.TestCase):
    """Verify seeded timeouts, AIMD backoff, -image- deferral, billing 429s, and 5xx rewards."""

    def test_warehouse_and_feedback_seeding_drives_call1_adaptive_timeout(self) -> None:
        slot = _synth_slot("synth-reasoning-slot", latency_p95_ms=1000, timeout_seconds=45)
        ctx: dict[str, Any] = {
            "models_catalog": {"models": [slot]},
            "eval_runtime_policy": EvalRuntimePolicy(
                slow_lane_latency_p95_ms=2500, slow_lane_timeout_seconds=90.0
            ),
            "warehouse_signals": {
                "synth-reasoning-slot": {
                    "latency_ms": 72_000.0,
                    "p95_latency_ms": 80_000.0,
                    "capability_runs": 12,
                }
            },
            "routing_feedback": {
                "slot_outcomes": {
                    "synth-fast-slot": {"median_latency_ms": 986.0},
                }
            },
        }
        ctrl = resolve_sweep_admission_controller(ctx)
        self.assertEqual(ctrl.rolling.seeded_baseline_ms("synth-reasoning-slot"), 72_000.0)
        self.assertEqual(ctrl.rolling.seeded_baseline_ms("synth-fast-slot"), 986.0)
        call1 = ctrl.admit(slot, base_timeout_seconds=45.0, base_concurrency=4)
        self.assertTrue(call1.admitted)
        self.assertEqual(call1.recommended_timeout_seconds, 120.0)
        self.assertEqual(call1.recommended_concurrency, 4)

        tracker = CycleBudgetTracker(
            CycleBudgetConfig(policy_id="synth", max_latency_ms=120_000, max_wall_clock_seconds=600)
        )
        self.assertEqual(
            effective_job_timeout_seconds(ctx, tracker, slot_id="synth-reasoning-slot"), 120.0
        )
        tight = CycleBudgetTracker(
            CycleBudgetConfig(policy_id="synth", max_latency_ms=120_000, max_wall_clock_seconds=55)
        )
        clamped = effective_job_timeout_seconds(ctx, tight, slot_id="synth-reasoning-slot")
        assert clamped is not None
        self.assertLessEqual(clamped, 55.0)
        gate = SlowLaneGate(ctx["models_catalog"], admission=ctrl)
        self.assertTrue(gate.is_slow_slot("synth-reasoning-slot"))

    def test_first_timeout_opens_zero_lockout_drops_concurrency_and_expands_timeout(self) -> None:
        clock = _SynthClock(20_000.0)
        aimd = AimdPolicy(1, 0.5, 1, 4, 30, ("retry-after", "x-ratelimit-*"))
        fast_slot = _synth_slot("synth-fast-lite", latency_p95_ms=986, timeout_seconds=30)
        with tempfile.TemporaryDirectory() as tmp:
            gov = QuotaGovernor(aimd, state_path=Path(tmp) / "quota.json", clock=clock)
            ctrl = TelemetryAdmissionController(
                governor=gov,
                clock=clock,
                routing_feedback={"slot_outcomes": {"synth-fast-lite": {"median_latency_ms": 986}}},
            )
            ctrl.record_outcome(
                fast_slot,
                latency_ms=30_000,
                succeeded=False,
                timed_out=True,
                failure_reason="provider_timeout",
            )
            self.assertEqual(ctrl.rolling.timeout_streak("synth-fast-lite"), 1)
            self.assertEqual(gov.status()["slot_cooldowns"], [])
            next_dec = ctrl.admit(fast_slot, base_timeout_seconds=30.0, base_concurrency=4)
            self.assertTrue(next_dec.admitted)
            self.assertEqual(next_dec.remaining_seconds, 0.0)
            self.assertEqual(next_dec.recommended_concurrency, 2)
            assert next_dec.recommended_timeout_seconds is not None
            self.assertGreater(next_dec.recommended_timeout_seconds, 30.0)
            gate = SlowLaneGate({"models": [fast_slot]}, admission=ctrl)
            self.assertTrue(gate.is_slow_slot("synth-fast-lite"))

            ctx: dict[str, Any] = {
                "models_catalog": {"models": [fast_slot]},
                "quota_governor": gov,
                "local_slot_set": set(),
            }
            self.assertEqual(record_slot_timeout_cooldown("synth-fast-lite", None, ctx), 0.0)

    def test_repeated_timeouts_scale_backoff_by_latency_and_recover_via_single_flight_reprobe(
        self,
    ) -> None:
        pol = AdmissionPolicy(
            max_timeout_backoff_seconds=60.0,
            timeout_backoff_min_streak=2,
            min_adaptive_timeout_seconds=15.0,
            reprobe_max_in_flight=1,
        )
        self.assertEqual(
            compute_dynamic_timeout_backoff_seconds(
                timeout_streak=1, observed_p50_ms=986.0, policy=pol
            ),
            0.0,
        )
        self.assertEqual(
            compute_dynamic_timeout_backoff_seconds(
                timeout_streak=2, observed_p50_ms=986.0, policy=pol
            ),
            1.0,
        )
        self.assertEqual(
            compute_dynamic_timeout_backoff_seconds(
                timeout_streak=2, observed_p50_ms=20_000.0, policy=pol
            ),
            10.0,
        )
        self.assertEqual(
            compute_dynamic_timeout_backoff_seconds(
                timeout_streak=3, observed_p50_ms=20_000.0, policy=pol
            ),
            20.0,
        )
        self.assertEqual(
            compute_dynamic_timeout_backoff_seconds(
                timeout_streak=6, observed_p50_ms=20_000.0, policy=pol
            ),
            60.0,
        )
        self.assertEqual(
            compute_dynamic_timeout_backoff_seconds(
                timeout_streak=2, observed_p50_ms=None, policy=pol
            ),
            1.5,
        )
        win = RollingOutcomeWindow()
        win.seed_slot_baseline("synth-slow", 12_000.0)
        self.assertEqual(win.p50_latency_ms("synth-slow"), 12_000.0)

        clock = _SynthClock(30_000.0)
        aimd = AimdPolicy(1, 0.5, 1, 4, 30, ("retry-after", "x-ratelimit-*"))
        slow_slot = _synth_slot("synth-slow", latency_p95_ms=12_000, timeout_seconds=45)
        with tempfile.TemporaryDirectory() as tmp:
            gov = QuotaGovernor(aimd, state_path=Path(tmp) / "quota.json", clock=clock)
            ctrl = TelemetryAdmissionController(
                governor=gov,
                policy=pol,
                clock=clock,
                warehouse_signals={"synth-slow": {"latency_ms": 12_000.0}},
            )
            ctrl.record_outcome(slow_slot, latency_ms=45_000, succeeded=False, timed_out=True)
            self.assertTrue(ctrl.admit(slow_slot).admitted)
            ctrl.record_outcome(slow_slot, latency_ms=45_000, succeeded=False, timed_out=True)
            cooling = ctrl.admit(slow_slot)
            self.assertFalse(cooling.admitted)
            self.assertEqual(cooling.reason, "slot_timeout_cooling")
            self.assertAlmostEqual(cooling.remaining_seconds, 6.0, places=2)

            clock.now += 6.5
            probe = ctrl.admit(slow_slot, base_concurrency=4)
            self.assertTrue(probe.admitted)
            self.assertTrue(probe.is_reprobe)
            self.assertEqual(probe.recommended_concurrency, 1)
            with ctrl.lease(slow_slot, decision=probe):
                blocked = ctrl.admit(slow_slot, base_concurrency=4)
                self.assertFalse(blocked.admitted)
                self.assertEqual(blocked.reason, "reprobe_in_flight")
            ctrl.record_outcome(slow_slot, latency_ms=11_500, succeeded=True, timed_out=False)
            self.assertEqual(ctrl.rolling.timeout_streak("synth-slow"), 0)
            recovered = ctrl.admit(slow_slot, base_concurrency=4)
            self.assertTrue(recovered.admitted)
            self.assertFalse(recovered.is_reprobe)

    def test_image_preview_models_defer_to_image_video_before_outbound_calls(self) -> None:
        self.assertEqual(
            classify_model_modality("models/synth-3-pro-image-preview", "synth_prov"),
            "image_video",
        )
        self.assertEqual(
            classify_model_modality("synth-org/synth-4-image", "synth_prov"),
            "image_video",
        )
        self.assertEqual(
            classify_model_modality("synth-org/synth-3.5-flash-lite", "synth_prov"),
            "chat",
        )
        lc = classify_model_lifecycle_state("models/synth-3-pro-image-preview", "synth_prov")
        self.assertEqual(lc["lifecycle_state"], LIFECYCLE_DEFERRED_MODALITY)
        self.assertEqual(lc["modality"], "image_video")
        self.assertEqual(lc["required_harness"], "multimodal_media_eval")
        holding = collect_deferred_modality_models(
            {"synth_prov": ["models/synth-3-pro-image-preview", "synth-org/synth-3.5-flash-lite"]}
        )
        self.assertEqual(holding["count"], 1)
        self.assertEqual(holding["by_modality"], {"image_video": 1})
        self.assertFalse(holding["catalogs_mutated"])

    def test_http_429_plan_and_billing_details_quarantines_variant_and_keeps_pool_open(
        self,
    ) -> None:
        body = (
            '{"error":{"message":"You exceeded your current quota, please check your plan '
            'and billing details."}}'
        )
        self.assertTrue(is_billing_exhaustion_error(body))
        self.assertTrue(
            is_billing_exhaustion_error("Please review billing details for this model.")
        )
        err = classify_http_status_error(
            429, model_id="synth-shared-slot", safe_detail=body, retry_after_seconds=1542
        )
        self.assertEqual(err.failure_id, "billing_required")
        self.assertFalse(err.retryable)
        self.assertEqual(negative_framing_detector(err.plain_english_guidance), [])
        self.assertIsNone(pressure_scope(429, "billing_required", detail=body))
        self.assertIsNone(pressure_scope(429, "rate_limit_exceeded", detail=body))

        clock = _SynthClock(40_000.0)
        aimd = AimdPolicy(1, 0.5, 1, 4, 30, ("retry-after", "x-ratelimit-*"))
        shared_slot = _synth_slot("synth-shared-slot", upstream_model="synth-flash-lite")
        with tempfile.TemporaryDirectory() as tmp:
            gov = QuotaGovernor(aimd, state_path=Path(tmp) / "quota.json", clock=clock)
            req = ModelInvocationRequest(
                model_id="synth-shared-slot",
                provider="synth_provider",
                adapter_type="openai_compatible",
                projected_slice={},
                projected_prompt="hello",
                endpoint_url="https://synth-provider.invalid/v1",
                upstream_model="models/synth-3-pro-image-preview",
                secret_ref="secret://local_env/workspace/synth_key",
                quota_pool_key="synth_provider:shared_pool",
            )
            execute_governed_http(
                req,
                lambda: HttpTransportResponse(
                    status_code=429, body=body, headers={"retry-after": "1542"}, latency_ms=110
                ),
                governor=gov,
            )
            ctrl = TelemetryAdmissionController(governor=gov, clock=clock)
            scope = ctrl.record_outcome(
                shared_slot,
                upstream_model="models/synth-3-pro-image-preview",
                succeeded=False,
                status_code=429,
                failure_reason="billing_required",
                error_detail=body,
                billing_required=True,
            )
            self.assertEqual(scope, "variant")
            self.assertFalse(
                ctrl.admit(shared_slot, upstream_model="models/synth-3-pro-image-preview").admitted
            )
            base_dec = ctrl.admit(shared_slot, upstream_model="synth-flash-lite")
            self.assertTrue(base_dec.admitted)
            self.assertEqual(base_dec.remaining_seconds, 0.0)

        var_metric = extract_run_metric(
            {
                "pass_index": 1,
                "tested_role": "drafter",
                "slot_id": "synth-shared-slot",
                "display_slot_id": "synth-shared-slot[models/synth-3-pro-image-preview]",
                "upstream_model_override": "models/synth-3-pro-image-preview",
                "is_exploration_variant": True,
                "checker_slot_id": "synth-checker",
                "case": {"case_id": "synth_c1"},
            },
            {
                "status": "error",
                "agreement_status": "blocked",
                "drafter": {
                    "status": "error",
                    "error": {"status_code": 429, "failure_id": "billing_required", "detail": body},
                },
            },
        )
        self.assertEqual(var_metric["failure_reason"], "billing_tier_unavailable")
        self.assertIsNone(var_metric["reward_signal"])

    def test_transient_5xx_infra_faults_keep_neutral_reward_preserving_passing_average(
        self,
    ) -> None:
        for reason in ("http_500", "http_502", "http_503", "http_504", "service_unavailable"):
            self.assertTrue(
                is_neutral_reward_metric({"status": "blocked", "failure_reason": reason})
            )
        self.assertTrue(
            is_neutral_reward_metric(
                {
                    "status": "blocked",
                    "last_http_status": 503,
                    "failure_reason": "model_unavailable",
                }
            )
        )
        job = {
            "pass_index": 1,
            "tested_role": "drafter",
            "slot_id": "synth-flash-lite",
            "display_slot_id": "synth-flash-lite",
            "checker_slot_id": "synth-checker",
            "case": {"case_id": "synth_c1"},
        }
        pass_metric = extract_run_metric(
            job,
            {
                "status": "ok",
                "agreement_status": "agreed",
                "drafter": {
                    "status": "ok",
                    "latency_ms": 986,
                    "input_tokens": 20,
                    "output_tokens": 12,
                },
                "mismatch_checker": {
                    "status": "ok",
                    "parsed_json": {
                        "verdict": "approved",
                        "agreed": True,
                        "mismatches": [],
                        "unverified_claims": [],
                        "scope_violations": [],
                        "blocking_gate_ids": [],
                        "confidence": 0.95,
                        "plain_english_summary": "Aligned.",
                    },
                },
                "gates": {"passed": True},
                "rl_trajectory_record": {"reward_signal": 1.0},
            },
        )
        blip_503 = extract_run_metric(
            {**job, "pass_index": 2},
            {
                "status": "error",
                "agreement_status": "blocked",
                "drafter": {
                    "status": "error",
                    "error": {
                        "status_code": 503,
                        "failure_id": "model_unavailable",
                        "detail": "Service temporarily unavailable",
                    },
                },
                "rl_trajectory_record": {"reward_signal": -1.0},
            },
        )
        self.assertEqual(blip_503["failure_reason"], "upstream_503_overloaded")
        self.assertIsNone(blip_503["reward_signal"])
        summary = summarize_sweep_results([pass_metric, blip_503])
        stats = summary["by_slot"]["synth-flash-lite"]
        self.assertEqual(stats["pass_rate"], 1.0)
        self.assertEqual(stats["avg_reward"], 1.0)

        offline_row = trajectory_to_run_record(
            {
                "selected_model_id": "synth-flash-lite",
                "step_name": "eval_case_1",
                "status": "blocked",
                "failure_ids": ["http_503"],
                "reward_signal": -1.0,
            }
        )
        self.assertTrue(offline_row["transient_error"])
        self.assertIsNone(offline_row["reward_signal"])


if __name__ == "__main__":
    unittest.main()
