"""Synthetic tests for HTTP 429 diagnostics, cooldown guards, fault separation, and modalities."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from adapters.budget import CycleBudgetConfig, CycleBudgetTracker
from adapters.contracts import AdapterTransportError, ModelInvocationRequest
from adapters.eval_parts.benchmarks.benchmarks import attach_benchmark_grade
from adapters.eval_parts.canaries.canary_runner import rollup_job_budget
from adapters.eval_parts.execution.job_guards import (
    RATE_LIMIT_SHORT_CIRCUIT_REASON,
    SlotFaultShortCircuit,
)
from adapters.eval_parts.execution.jobs import run_scheduled_jobs
from adapters.eval_parts.faults.failure_reasons import extract_http_diagnostics
from adapters.eval_parts.faults.infra_faults import is_infra_fault_metric
from adapters.eval_parts.scheduling.exploration import (
    classify_model_modality,
    is_chat_capable_model,
    load_non_chat_modality_patterns,
    plan_exploration_rotation,
)
from adapters.eval_parts.scoring.digest import (
    build_routing_feedback_snapshot,
    summarize_sweep_results,
)
from adapters.eval_parts.scoring.metrics import extract_run_metric
from adapters.eval_parts.scoring.scoreboard import (
    derive_actionable_recommendations,
    format_actionable_scoreboard,
)
from adapters.quota import (
    format_quota_governor_lines,
    peek_slot_cooldown,
    reset_shared_governor,
)
from adapters.quota_parts.buckets import derive_bucket_key, derive_pool_key
from adapters.quota_parts.governor import QuotaGovernor
from adapters.quota_parts.policy import AimdPolicy
from adapters.transport_parts.constants import HttpTransportResponse
from adapters.transport_parts.invoke_flow import invoke
from adapters.transport_parts.status import classify_http_status_error

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.gates import negative_framing_detector
from mprovenAI.harness.validate import load_schema, validate_payload

_SYNTH_PATTERNS = ("x-ratelimit-remaining-*", "x-ratelimit-reset-*", "retry-after")


class _SynthClock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        delay = max(0.0, float(seconds))
        self.slept.append(delay)
        self.now += delay


def _synth_policy() -> AimdPolicy:
    return AimdPolicy(1, 0.5, 1, 4, 30, _SYNTH_PATTERNS)


def _synth_request(**overrides: Any) -> ModelInvocationRequest:
    base: dict[str, Any] = {
        "model_id": "synth-slot-cloud",
        "adapter_type": "openai_compatible",
        "projected_slice": {"phase": "INIT"},
        "projected_prompt": "{}",
        "endpoint_url": "https://synth-provider.invalid/v1",
        "provider": "synth-provider",
        "secret_ref": "secret://local_env/workspace/synth_key",
        "rpm_limit": 30,
        "tpm_limit": 10000,
    }
    base.update(overrides)
    return ModelInvocationRequest(**base)


class _SynthAdapter:
    def __init__(self, transport: Any) -> None:
        self._supported_adapter_types = frozenset({"openai_compatible"})
        self._http_transport = transport

    def build_request_url(self, request: ModelInvocationRequest) -> str:
        return str(request.endpoint_url)

    def build_request_headers(
        self, request: ModelInvocationRequest, secret_resolver: Any = None
    ) -> dict[str, str]:
        del request, secret_resolver
        return {"Content-Type": "application/json"}

    def build_request_payload(self, request: ModelInvocationRequest) -> dict[str, str]:
        return {"model": request.model_id}

    def parse_response_body(self, raw_body: str) -> tuple[dict[str, str], int, int, str]:
        del raw_body
        return {"phase_delta": "ok"}, 4, 4, "ok"


def _synth_benchmark_case(case_id: str = "synth-case-verdict") -> dict[str, Any]:
    return {
        "case_id": case_id,
        "step_name": f"eval_benchmark_{case_id}",
        "prompt": "Emit structured JSON.",
        "input_text": "synth payload",
        "checker_prompt": "Verify JSON.",
        "suite_id": "synth-suite",
        "domain": "schema_compliance",
        "split": "dev",
        "rubric": {
            "checks": [
                {
                    "check_id": "audit_verdict_schema",
                    "grader": "schema",
                    "required_keys": ["verdict", "confidence"],
                }
            ]
        },
    }


def _synth_job(
    slot_id: str,
    case_id: str,
    *,
    upstream_override: str | None = None,
    is_explore: bool = False,
) -> dict[str, Any]:
    display = f"{slot_id}[{upstream_override}]" if upstream_override else slot_id
    return {
        "pass_index": 1,
        "tested_role": "drafter",
        "slot_id": slot_id,
        "display_slot_id": display,
        "upstream_model_override": upstream_override,
        "is_exploration_variant": is_explore,
        "checker_slot_id": "synth-checker",
        "case": _synth_benchmark_case(case_id),
    }


def _synth_429_report(
    slot_id: str,
    detail: str,
    *,
    retry_after: int | None = 18,
    quota_source: str = "provider_header",
) -> dict[str, Any]:
    return {
        "status": "blocked",
        "agreement_status": "blocked",
        "drafter": {
            "status": "error",
            "model_id": slot_id,
            "latency_ms": 42,
            "output_text": "",
            "error": {
                "failure_id": "rate_limit_exceeded",
                "status_code": 429,
                "detail": detail,
                "retry_after_seconds": retry_after,
                "quota_source": quota_source,
            },
        },
        "mismatch_checker": {"status": "skipped"},
        "gates": {"passed": True},
        "metrics": {"total_latency_ms": 42},
        "rl_trajectory_record": {"reward_signal": -0.2, "failure_ids": ["rate_limit_exceeded"]},
    }


class TestHttp429DiagnosticsAndHotPools(unittest.TestCase):
    """Verify redacted 429 body + retry_after + quota_source surfacing and full hot-pool display."""

    def tearDown(self) -> None:
        reset_shared_governor(None)

    def test_429_surfaces_redacted_body_retry_after_and_quota_source(self) -> None:
        raw_body = json.dumps(
            {
                "error": {
                    "message": (
                        "RPM burst exceeded for user@example.com "
                        f"with Bearer {'Z' * 24}; daily quota intact."
                    )
                }
            }
        )
        err = classify_http_status_error(
            429,
            model_id="synth-slot-a",
            safe_detail=raw_body,
            retry_after_seconds=22,
            quota_source="provider_header",
        )
        self.assertEqual(err.failure_id, "rate_limit_exceeded")
        self.assertEqual(err.retry_after_seconds, 22)
        self.assertIn("RPM burst exceeded", str(err))
        self.assertIn("retry_after=22s", str(err))
        self.assertIn("quota_source=provider_header", str(err))
        self.assertNotIn("user@example.com", str(err))
        self.assertNotIn("Z" * 24, str(err))

        clock = _SynthClock()
        with tempfile.TemporaryDirectory() as tmp:
            governor = QuotaGovernor(
                _synth_policy(),
                state_path=Path(tmp) / "quota.json",
                clock=clock,
                sleeper=clock.sleep,
            )
            reset_shared_governor(governor)

            def transport_429(_u: str, _h: Any, _b: bytes, _t: int) -> HttpTransportResponse:
                return HttpTransportResponse(
                    429,
                    json.dumps({"error": {"message": "Upstream congestion on tier"}}),
                    {"Retry-After": "15s", "X-RateLimit-Remaining-Requests": "0"},
                    19,
                )

            with self.assertRaises(AdapterTransportError) as ctx:
                invoke(_SynthAdapter(transport_429), _synth_request())
            raised = ctx.exception
            self.assertEqual(raised.status_code, 429)
            self.assertEqual(raised.retry_after_seconds, 15)
            self.assertIn("Upstream congestion on tier", str(raised))
            self.assertIn("retry_after=15s", str(raised))
            self.assertIn("quota_source=provider_header", str(raised))

        code, reason = extract_http_diagnostics(
            _synth_429_report(
                "synth-slot-a",
                json.dumps({"error": {"message": "Daily quota exhausted"}}),
                retry_after=60,
                quota_source="catalog_fallback",
            )["drafter"]
        )
        self.assertEqual(code, 429)
        assert reason is not None
        self.assertIn("Daily quota exhausted", reason)
        self.assertIn("retry_after=60s", reason)
        self.assertIn("quota_source=catalog_fallback", reason)

    def test_format_quota_governor_lines_renders_all_hot_buckets_pools_and_slots(self) -> None:
        payload = {
            "buckets": [
                {
                    "bucket_key": f"synth-hot-bucket-{i}",
                    "concurrency": 1,
                    "quota_source": "provider_header",
                    "cooldown_seconds": float(10 + i),
                }
                for i in range(6)
            ],
            "pools": [
                {
                    "pool_key": f"synth-pool-{i}",
                    "concurrency": 1,
                    "member_slots": [f"synth-slot-{i}"],
                    "quota_source": "provider_header",
                    "cooldown_seconds": float(5 + i),
                }
                for i in range(5)
            ],
            "slot_cooldowns": [
                {"fault_key": f"synth-slot-cool-{i}", "cooldown_seconds": float(3 + i)}
                for i in range(4)
            ],
        }
        card = "\n".join(format_quota_governor_lines(payload))
        for i in range(6):
            self.assertIn(f"synth-hot-bucket-{i}", card)
        for i in range(5):
            self.assertIn(f"pool synth-pool-{i}:", card)
        for i in range(4):
            self.assertIn(f"slot synth-slot-cool-{i}:", card)


class TestShortCircuitCooldownsAndBudgetExemption(unittest.TestCase):
    """Verify fast 429 short-circuiting, non-blocking cooldown skips, and budget accounting."""

    def test_429_short_circuit_thresholds_for_variants_vs_established_slots(self) -> None:
        sc = SlotFaultShortCircuit()
        var_job = _synth_job("synth-slot-a", "c1", upstream_override="synth-var-1", is_explore=True)
        rl_metric = {
            "fault_owner": "drafter",
            "checker_infra": False,
            "rate_limited": True,
            "failure_reason": "rate_limit_exceeded",
            "last_http_status": 429,
            "upstream_model_override": "synth-var-1",
            "is_exploration_variant": True,
        }
        # Variant trips on 1st HTTP 429 hit.
        self.assertTrue(sc.maybe_trip_from_metric(var_job, rl_metric))
        self.assertTrue(sc.is_tripped(var_job))
        self.assertEqual(
            sc.snapshot()["synth-slot-a[synth-var-1]"]["reason"], RATE_LIMIT_SHORT_CIRCUIT_REASON
        )

        # Established slot trips on 2 consecutive 429 hits and resets on intervening success.
        est_job = _synth_job("synth-slot-b", "c1")
        est_rl = {
            "fault_owner": "drafter",
            "checker_infra": False,
            "rate_limited": True,
            "failure_reason": "rate_limit_exceeded",
            "last_http_status": 429,
        }
        est_ok = {
            "fault_owner": None,
            "checker_infra": False,
            "rate_limited": False,
            "status": "ok",
        }
        self.assertFalse(sc.maybe_trip_from_metric(est_job, est_rl))
        self.assertFalse(sc.is_tripped(est_job))
        self.assertFalse(sc.maybe_trip_from_metric(est_job, est_ok))
        self.assertFalse(sc.maybe_trip_from_metric(est_job, est_rl))
        self.assertFalse(sc.is_tripped(est_job))
        self.assertTrue(sc.maybe_trip_from_metric(est_job, est_rl))
        self.assertTrue(sc.is_tripped(est_job))
        self.assertEqual(sc.snapshot()["synth-slot-b"]["reason"], RATE_LIMIT_SHORT_CIRCUIT_REASON)

        # Checker 429 leaves drafter slot untouched.
        other_job = _synth_job("synth-slot-c", "c1")
        checker_rl = {**est_rl, "fault_owner": "checker", "checker_infra": True}
        self.assertFalse(sc.maybe_trip_from_metric(other_job, checker_rl))
        self.assertFalse(sc.is_tripped(other_job))

    def test_non_blocking_cooldown_skips_immediately_without_sleeping_or_calling_runner(
        self,
    ) -> None:
        clock = _SynthClock(2_000.0)
        with tempfile.TemporaryDirectory() as tmp:
            governor = QuotaGovernor(
                _synth_policy(),
                state_path=Path(tmp) / "quota.json",
                clock=clock,
                sleeper=clock.sleep,
            )
            slot_entry: dict[str, Any] = {
                "model_id": "synth-slot-cooling",
                "provider": "synth-prov-cool",
                "endpoint_url": "https://cool.invalid/v1",
                "secret_ref": "secret://local_env/workspace/cool_key",
                "rpm_limit": 30,
                "tpm_limit": 10000,
            }
            bkey = derive_bucket_key(
                provider=str(slot_entry["provider"]),
                endpoint_url=str(slot_entry["endpoint_url"]),
                secret_ref=str(slot_entry["secret_ref"]),
                quota_bucket_key=None,
            )
            pkey = derive_pool_key(
                provider=str(slot_entry["provider"]),
                endpoint_url=str(slot_entry["endpoint_url"]),
                secret_ref=str(slot_entry["secret_ref"]),
                quota_pool_key=None,
            )
            governor.record_pressure(
                bkey,
                {"quota_source": "provider_header", "retry_after_seconds": 30},
                rpm_limit=30,
                tpm_limit=10000,
                slot_id=str(slot_entry["model_id"]),
                pool_key=pkey,
            )
            rem, _ = peek_slot_cooldown(slot_entry, governor=governor)
            self.assertEqual(rem, 30.0)

            calls = 0

            def should_not_run(_p: str, _i: str, **_kw: Any) -> dict[str, Any]:
                nonlocal calls
                calls += 1
                return {}

            tracker = CycleBudgetTracker(
                CycleBudgetConfig(
                    halt_on_consecutive_failures=2,
                    halt_conditions=("consecutive_failure_cap_reached",),
                )
            )
            ctx: dict[str, Any] = {
                "local_slot_set": set(),
                "models_catalog": {"models": [slot_entry]},
                "backends": {},
                "preferred_secret_backend": None,
                "gate_loop_runner": should_not_run,
                "custom_gate_loop_runner": True,
                "trajectory_log_path": None,
                "catalogs_dir": None,
                "discovery": {"scope": "cloud"},
                "budget_tracker": tracker,
                "quota_governor": governor,
                "cooldown_skip_threshold_seconds": 5.0,
                "rotate_checker": False,
                "shared_loop_kwargs": {},
            }
            jobs = [_synth_job("synth-slot-cooling", f"synth-c{i}") for i in (1, 2, 3)]
            runs = run_scheduled_jobs(jobs, ctx=ctx, max_concurrency=2)
            self.assertEqual(calls, 0)
            self.assertEqual(clock.slept, [])
            self.assertEqual(len(runs), 3)
            self.assertTrue(all(r["failure_reason"] == "skipped_pool_cooling" for r in runs))
            self.assertTrue(all(r["infra_fault"] is True for r in runs))
            self.assertTrue(all("benchmark_passed" not in r for r in runs))
            self.assertFalse(tracker.halted)
            self.assertEqual(tracker.snapshot()["usage"]["consecutive_failures"], 0)
            self.assertEqual(tracker.snapshot()["usage"]["iterations_used"], 0)

    def test_infra_faults_exempt_from_consecutive_failure_cap_while_capability_failures_halt(
        self,
    ) -> None:
        tracker = CycleBudgetTracker(
            CycleBudgetConfig(
                halt_on_consecutive_failures=2,
                halt_conditions=("consecutive_failure_cap_reached",),
            )
        )
        infra_metrics: list[dict[str, Any]] = [
            {"status": "blocked", "failure_reason": "rate_limit_exceeded", "rate_limited": True},
            {"status": "blocked", "failure_reason": "skipped_pool_cooling", "infra_fault": True},
            {
                "status": "blocked",
                "failure_reason": "access_gated",
                "fault_class": "UPSTREAM_ACCESS_GATE",
            },
            {
                "status": "blocked",
                "failure_reason": "model_unavailable",
                "fault_class": "UPSTREAM_PROVIDER_FAULT",
            },
            {"status": "blocked", "failure_reason": "provider_timeout", "job_timed_out": True},
            {
                "status": "blocked",
                "failure_reason": "endpoint_unreachable",
                "transient_error": True,
            },
        ]
        for metric in infra_metrics:
            rollup_job_budget(tracker, None, metric)
        self.assertFalse(tracker.halted)
        self.assertEqual(tracker.snapshot()["usage"]["consecutive_failures"], 0)

        # Real capability failures increment and trip consecutive_failure_cap_reached at 2.
        cap_fail = {
            "status": "blocked",
            "agreement_status": "disagreement_flagged",
            "failure_reason": "rubric_failed",
            "infra_fault": False,
        }
        rollup_job_budget(tracker, None, cap_fail)
        self.assertFalse(tracker.halted)
        rollup_job_budget(tracker, None, cap_fail)
        self.assertTrue(tracker.halted)
        self.assertEqual(tracker.halt_reason, "consecutive_failure_cap_reached")


class TestCapabilityVsInfraFaultSeparation(unittest.TestCase):
    """Verify infra faults stay out of rubric failures, 0% pass, UNRELIABLE, and VERDICT_DRIFT."""

    def test_rate_limited_model_shows_n0_capability_trials_and_no_rubric_penalty(self) -> None:
        job_rl = _synth_job("synth-slot-rl", "synth-audit-case")
        report_rl = _synth_429_report(
            "synth-slot-rl",
            json.dumps({"error": {"message": "RPM burst exceeded on free tier"}}),
            retry_after=25,
            quota_source="provider_header",
        )
        metric_rl = extract_run_metric(job_rl, report_rl)
        metric_rl = attach_benchmark_grade(metric_rl, job_rl, report_rl)
        self.assertTrue(metric_rl["infra_fault"])
        self.assertTrue(is_infra_fault_metric(metric_rl))
        self.assertNotIn("benchmark_passed", metric_rl)
        self.assertEqual(metric_rl["failed_checks"], [])
        self.assertEqual(metric_rl["failure_reason"], "rate_limit_exceeded")
        self.assertEqual(metric_rl["retry_after_seconds"], 25)
        self.assertEqual(metric_rl["quota_source"], "provider_header")

        # Healthy slot with 1 passing capability trial alongside the rate-limited slot.
        ok_run = {
            "slot_id": "synth-slot-ok",
            "case_id": "synth-audit-case",
            "status": "ok",
            "agreement_status": "agreed",
            "verdict_valid": True,
            "benchmark_passed": True,
            "failed_checks": [],
            "fault_owner": None,
            "checker_infra": False,
            "infra_fault": False,
            "latency_ms": 210,
            "input_tokens": 20,
            "output_tokens": 30,
            "rate_limited": False,
            "reward_signal": 1.0,
        }
        summary = summarize_sweep_results([metric_rl, ok_run])
        rl_stats = summary["by_slot"]["synth-slot-rl"]
        self.assertEqual(rl_stats["capability_runs"], 0)
        self.assertEqual(rl_stats["infra_fault_runs"], 1)
        self.assertEqual(rl_stats["rate_limit_hits"], 1)
        self.assertIsNone(rl_stats["capability_pass_rate"])
        self.assertNotIn("rubric:audit_verdict_schema", summary["failure_taxonomy"])
        self.assertEqual(summary["failure_taxonomy"].get("rate_limit_exceeded"), 1)

        recs = derive_actionable_recommendations(summary)
        recs_text = "\n".join(recs)
        self.assertIn("[RATE_LIMITED] synth-slot-rl:", recs_text)
        self.assertIn("RPM burst exceeded on free tier", recs_text)
        self.assertIn("retry_after=25s", recs_text)
        self.assertIn("quota_source=provider_header", recs_text)
        self.assertNotIn("[UNRELIABLE] synth-slot-rl", recs_text)
        self.assertNotIn("[VERDICT_DRIFT] synth-slot-rl", recs_text)

        card = format_actionable_scoreboard(
            {
                "elapsed_ms": 100,
                "runs": [metric_rl, ok_run],
                "summary": summary,
                "recommendations": recs,
            }
        )
        self.assertEqual(negative_framing_detector(card), [])
        rl_line = next(line for line in card.splitlines() if line.startswith("synth-slot-rl"))
        self.assertIn("n=0", rl_line)
        self.assertNotIn("0%", rl_line)
        self.assertNotIn("Case review:", card)

        fb = build_routing_feedback_snapshot(summary, now_utc="2026-12-24T00:00:00Z")
        self.assertEqual(fb["slot_outcomes"]["synth-slot-rl"]["health_status"], "rate_limited")


class TestDeclarativeModalityTagging(unittest.TestCase):
    """Verify declarative non_chat_modality_patterns schema, tags, and exploration skips."""

    def test_schema_and_live_catalog_modality_classification(self) -> None:
        schema = load_schema(Path("catalogs/schemas/onboarding_profiles.json"))
        live_profiles, p_err = load_catalog_payload(Path("catalogs/onboarding_profiles.json"))
        self.assertIsNone(p_err)
        assert live_profiles is not None
        self.assertEqual(validate_payload(live_profiles, schema), [])
        # Backwards compatibility: omitting non_chat_modality_patterns remains schema-valid.
        legacy_only = {"non_chat_model_patterns": ["audio"], "profiles": []}
        self.assertEqual(validate_payload(legacy_only, schema), [])

        mod_map = load_non_chat_modality_patterns(Path("catalogs"))
        expected_modalities = {
            "completions_fim",
            "ner_extraction",
            "batch_endpoint",
            "audio_tts",
            "audio_stt",
            "embeddings",
            "rerank",
            "moderation",
            "image_video",
        }
        self.assertTrue(expected_modalities.issubset(set(mod_map.values())))

        cases = [
            ("synth/starcoder-15b", "completions_fim"),
            ("synth/code-fim-7b", "completions_fim"),
            ("synth/gliner-large-v2", "ner_extraction"),
            ("synth/entity-ner-v1", "ner_extraction"),
            ("synth/general-chat:batch", "batch_endpoint"),
            ("synth/voice-tts-v1", "audio_tts"),
            ("synth/whisper-large", "audio_stt"),
            ("synth/text-embed-v3", "embeddings"),
            ("synth/passage-rerank-v1", "rerank"),
            ("synth/content-moderation-v2", "moderation"),
            ("synth/flux-diffusion-v1", "image_video"),
            ("synth/confirm-general-chat-70b", "chat"),
        ]
        for model_id, expected in cases:
            self.assertEqual(
                classify_model_modality(model_id, catalogs_dir=Path("catalogs")), expected
            )
        self.assertTrue(
            is_chat_capable_model("synth/confirm-general-chat-70b", catalogs_dir=Path("catalogs"))
        )
        self.assertFalse(
            is_chat_capable_model("synth/starcoder-15b", catalogs_dir=Path("catalogs"))
        )

    def test_exploration_skips_non_chat_modalities_with_attribution_and_zero_cooldowns(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalogs = root / "catalogs"
            catalogs.mkdir(parents=True, exist_ok=True)
            live_profiles, p_err = load_catalog_payload(Path("catalogs/onboarding_profiles.json"))
            self.assertIsNone(p_err)
            assert live_profiles is not None
            (catalogs / "onboarding_profiles.json").write_text(
                json.dumps(live_profiles),
                encoding="utf-8",
            )
            (catalogs / "models_retired.json").write_text(
                json.dumps({"retired_models": []}), encoding="utf-8"
            )
            cache = root / "ledger" / "provider_models_cache.json"
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "providers": {
                            "synth-prov-alpha|https://alpha.invalid/v1": {
                                "provider": "synth-prov-alpha",
                                "endpoint_url": "https://alpha.invalid/v1",
                                "reachable": True,
                                "discovered_models": [
                                    "synth-up-base",
                                    "synth/starcoder-15b",
                                    "synth/gliner-base-v2",
                                    "synth/chat-model:batch",
                                    "synth/text-embed-v3",
                                    "synth/chat-candidate-1",
                                ],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            state_path = root / "ledger" / "explore_state.json"
            models = {
                "models": [
                    {
                        "model_id": "synth-slot-a",
                        "provider": "synth-prov-alpha",
                        "upstream_model": "synth-up-base",
                    }
                ]
            }
            plan = plan_exploration_rotation(
                models,
                ["synth-slot-a"],
                workspace_root=root,
                provider_cache_path=cache,
                explore_state_path=state_path,
                quota_state={},
                now=1_000.0,
            )
            picked = [v["upstream_model"] for v in plan["explore_variants"]]
            self.assertEqual(picked, ["synth/chat-candidate-1"])
            skipped = plan["skipped_by_modality"]
            self.assertEqual(skipped["completions_fim"], ["synth-prov-alpha|synth/starcoder-15b"])
            self.assertEqual(skipped["ner_extraction"], ["synth-prov-alpha|synth/gliner-base-v2"])
            self.assertEqual(skipped["batch_endpoint"], ["synth-prov-alpha|synth/chat-model:batch"])
            self.assertEqual(skipped["embeddings"], ["synth-prov-alpha|synth/text-embed-v3"])
            self.assertEqual(plan["skipped_degraded_models"], [])
            # Verify persisted explore_state recorded zero degraded cooldowns.
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["degraded_cooldowns"], {})


if __name__ == "__main__":
    unittest.main()
