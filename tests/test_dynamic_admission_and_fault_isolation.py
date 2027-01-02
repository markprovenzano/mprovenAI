"""Synthetic regression tests for dynamic admission, fault isolation, and maintain."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.budget import CycleBudgetConfig, CycleBudgetTracker
from adapters.eval_parts.execution.jobs import run_scheduled_jobs
from adapters.eval_parts.scoring.digest import summarize_sweep_results
from adapters.onboarding_parts.model_health import ModelHealthRequest, maintain_model_slots
from adapters.quota_parts.admission import TelemetryAdmissionController
from adapters.quota_parts.admission_policy import AdmissionPolicy
from adapters.quota_parts.buckets import derive_bucket_key, derive_pool_key
from adapters.quota_parts.governor import QuotaGovernor
from adapters.quota_parts.policy import AimdPolicy

_SYNTH_PATTERNS = ("x-ratelimit-remaining-*", "x-ratelimit-reset-*", "retry-after")


class _SynthClock:
    def __init__(self, now: float = 10_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _synth_slot(slot_id: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "model_id": slot_id,
        "provider": "synth-prov-alpha",
        "adapter_type": "openai_compatible",
        "endpoint_url": "https://synth-alpha.invalid/v1",
        "upstream_model": "synth-org/synth-alpha-7b",
        "api_path": "/chat/completions",
        "health_paths": ["/models"],
        "secret_ref": "secret://local_env/workspace/synth_key_a",
        "fallback_chain": [],
        "context_window": 32768,
        "max_output_tokens": 2048,
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "latency_p95_ms": 800,
        "tier": "balanced",
        "privacy_tier": "cloud_zero_retention",
        "rpm_limit": 30,
        "tpm_limit": 100000,
        "timeout_seconds": 30,
        "status": "active",
    }
    base.update(overrides)
    return base


def _synth_job(slot_id: str, case_id: str, upstream: str | None = None) -> dict[str, Any]:
    return {
        "pass_index": 1,
        "tested_role": "drafter",
        "slot_id": slot_id,
        "display_slot_id": f"{slot_id}[{upstream}]" if upstream else slot_id,
        "upstream_model_override": upstream,
        "is_exploration_variant": bool(upstream),
        "checker_slot_id": "synth-checker",
        "case": {
            "case_id": case_id,
            "step_name": f"synth_step_{case_id}",
            "prompt": "Emit JSON.",
            "input_text": "synth",
            "checker_prompt": "Verify JSON.",
        },
    }


def _ok_gate_report(upstream: str = "synth-org/synth-alpha-7b") -> dict[str, Any]:
    verdict = {
        "verdict": "approved",
        "agreed": True,
        "mismatches": [],
        "unverified_claims": [],
        "scope_violations": [],
        "blocking_gate_ids": [],
        "confidence": 0.96,
        "plain_english_summary": "Verified clean.",
    }
    return {
        "status": "ok",
        "agreement_status": "agreed",
        "drafter": {"status": "ok", "upstream_model": upstream, "latency_ms": 120},
        "mismatch_checker": {"status": "ok", "parsed_json": verdict},
        "gates": {"passed": True},
        "metrics": {"total_latency_ms": 120},
        "rl_trajectory_record": {"reward_signal": 1.0},
    }


class TestDynamicAdmissionAndRecovery(unittest.TestCase):
    """Verify hard 429 zero-dispatch gate, zero-burn skip stats, decay, and bounded re-probe."""

    def test_429_retry_after_zero_dispatch_and_bounded_reprobe_recovery(self) -> None:
        clock = _SynthClock(20_000.0)
        slot = _synth_slot("synth-slot-429")
        bkey = derive_bucket_key(
            provider=slot["provider"],
            endpoint_url=slot["endpoint_url"],
            secret_ref=slot["secret_ref"],
            quota_bucket_key=None,
        )
        pkey = derive_pool_key(
            provider=slot["provider"],
            endpoint_url=slot["endpoint_url"],
            secret_ref=slot["secret_ref"],
            quota_pool_key=None,
        )
        with tempfile.TemporaryDirectory() as tmp:
            gov = QuotaGovernor(
                AimdPolicy(1, 0.5, 1, 4, 30, _SYNTH_PATTERNS),
                state_path=Path(tmp) / "quota.json",
                clock=clock,
            )
            gov.record_pressure(
                bkey,
                {"quota_source": "provider_header", "retry_after_seconds": 3},
                rpm_limit=30,
                tpm_limit=100000,
                slot_id=slot["model_id"],
                pool_key=pkey,
            )
            admission = TelemetryAdmissionController(governor=gov, clock=clock)
            calls = 0

            def _should_not_dispatch(*_a: Any, **_kw: Any) -> dict[str, Any]:
                nonlocal calls
                calls += 1
                return _ok_gate_report()

            tracker = CycleBudgetTracker(CycleBudgetConfig(max_iterations=5))
            ctx: dict[str, Any] = {
                "local_slot_set": set(),
                "models_catalog": {"models": [slot]},
                "backends": {},
                "preferred_secret_backend": None,
                "gate_loop_runner": _should_not_dispatch,
                "custom_gate_loop_runner": True,
                "trajectory_log_path": None,
                "catalogs_dir": None,
                "discovery": {"scope": "cloud"},
                "budget_tracker": tracker,
                "quota_governor": gov,
                "admission_controller": admission,
                "rotate_checker": False,
                "shared_loop_kwargs": {},
            }
            runs = run_scheduled_jobs(
                [_synth_job("synth-slot-429", "c1"), _synth_job("synth-slot-429", "c2")],
                ctx=ctx,
                max_concurrency=2,
            )
            self.assertEqual(calls, 0)
            self.assertEqual(tracker.snapshot()["usage"]["iterations_used"], 0)
            self.assertTrue(all(r["reward_signal"] is None for r in runs))
            self.assertTrue(all(r["quota_source"] == "provider_header" for r in runs))
            summary = summarize_sweep_results(runs)
            self.assertEqual(summary["by_slot"]["synth-slot-429"]["runs"], 0)
            self.assertEqual(summary["by_slot"]["synth-slot-429"]["skipped_cooling_runs"], 2)

            clock.now += 4.0
            first_probe = admission.admit(slot)
            self.assertTrue(first_probe.admitted)
            self.assertTrue(first_probe.is_reprobe)
            with admission.lease(slot, decision=first_probe):
                second_probe = admission.admit(slot)
                self.assertFalse(second_probe.admitted)
                self.assertEqual(second_probe.reason, "reprobe_in_flight")
            admission.record_outcome(slot, latency_ms=95, succeeded=True)
            recovered = admission.admit(slot)
            self.assertTrue(recovered.admitted)
            self.assertFalse(recovered.is_reprobe)

    def test_stale_single_429_decays_below_multi_hour_lockout(self) -> None:
        clock = _SynthClock(30_000.0)
        slot = _synth_slot("synth-slot-stale")
        bkey = derive_bucket_key(
            provider=slot["provider"],
            endpoint_url=slot["endpoint_url"],
            secret_ref=slot["secret_ref"],
            quota_bucket_key=None,
        )
        pkey = derive_pool_key(
            provider=slot["provider"],
            endpoint_url=slot["endpoint_url"],
            secret_ref=slot["secret_ref"],
            quota_pool_key=None,
        )
        with tempfile.TemporaryDirectory() as tmp:
            gov = QuotaGovernor(
                AimdPolicy(1, 0.5, 1, 4, 30, _SYNTH_PATTERNS),
                state_path=Path(tmp) / "quota.json",
                clock=clock,
            )
            gov.record_pressure(
                bkey,
                {"quota_source": "provider_header", "retry_after_seconds": 7200},
                rpm_limit=30,
                tpm_limit=100000,
                slot_id=slot["model_id"],
                pool_key=pkey,
            )
            policy = AdmissionPolicy(single_429_max_lockout_seconds=120.0)
            admission = TelemetryAdmissionController(governor=gov, policy=policy, clock=clock)
            dec = admission.admit(slot)
            self.assertFalse(dec.admitted)
            self.assertGreaterEqual(dec.remaining_seconds, 7100.0)
            clock.now += 7201.0
            self.assertTrue(admission.admit(slot).admitted)

            gov.record_pressure(
                bkey,
                {"quota_source": "catalog_fallback", "retry_after_seconds": 7200},
                rpm_limit=30,
                tpm_limit=100000,
                slot_id=slot["model_id"],
                pool_key=pkey,
            )
            decayed = admission.admit(slot)
            self.assertFalse(decayed.admitted)
            self.assertLessEqual(decayed.remaining_seconds, 120.0)
            clock.now += 121.0
            self.assertTrue(admission.admit(slot).admitted)


class TestVariantIsolationMaintainAndTimeoutAdaptation(unittest.TestCase):
    """Verify variant-only 404/400 isolation, recency-scoped maintain, and timeout adaptation."""

    def test_variant_404_and_400_isolate_only_bad_variant_keeping_siblings_eligible(self) -> None:
        clock = _SynthClock(40_000.0)
        slot = _synth_slot("synth-slot-multi", upstream_model="synth-org/base")
        admission = TelemetryAdmissionController(clock=clock)
        scope_404 = admission.record_outcome(
            slot,
            upstream_model="synth-org/dead-404",
            succeeded=False,
            status_code=404,
            dead_model=True,
            failure_reason="http_404",
        )
        scope_400 = admission.record_outcome(
            slot,
            upstream_model="synth-org/tools-only",
            succeeded=False,
            status_code=400,
            error_detail="This endpoint requires a non-empty 'tools' array.",
            fault_class="SKIPPED_BY_MODALITY",
        )
        self.assertEqual(scope_404, "variant")
        self.assertEqual(scope_400, "variant")
        self.assertFalse(admission.admit(slot, upstream_model="synth-org/dead-404").admitted)
        self.assertFalse(admission.admit(slot, upstream_model="synth-org/tools-only").admitted)
        sibling = admission.admit(slot, upstream_model="synth-org/healthy-sibling")
        self.assertTrue(sibling.admitted)
        self.assertEqual(sibling.scope, "none")

    def test_maintain_requires_recent_evidence_no_healthy_passes_and_ignores_variants(self) -> None:
        now_dt = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
        stale_ts = (now_dt - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        recent_ts = (now_dt - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / "catalogs" / "models"
            dest.mkdir(parents=True)
            shutil.copyfile(Path("catalogs/models/01_core_slots.json"), dest / "01_core_slots.json")
            doc = json.loads((dest / "01_core_slots.json").read_text(encoding="utf-8"))
            slot_id = next(str(m["model_id"]) for m in doc["models"] if m.get("status") != "paused")
            qpath, fpath = root / "quota.json", root / "feedback.json"
            qpath.write_text(json.dumps({"version": 1, "buckets": {}, "slot_cooldowns": {}}))
            req = ModelHealthRequest(
                workspace_root=root,
                quota_state_path=qpath,
                routing_feedback_path=fpath,
                schema_path=Path("catalogs/schemas/models.json"),
                now=now_dt.timestamp(),
            )
            fpath.write_text(
                json.dumps(
                    {
                        "snapshot_at_utc": stale_ts,
                        "slot_outcomes": {
                            slot_id: {
                                "model_id": slot_id,
                                "failure_counts": {"provider_timeout": 4},
                            }
                        },
                    }
                )
            )
            self.assertEqual(maintain_model_slots(req)["proposals"], [])

            fpath.write_text(
                json.dumps(
                    {
                        "snapshot_at_utc": recent_ts,
                        "slot_outcomes": {
                            slot_id: {
                                "model_id": slot_id,
                                "sample_count": 3,
                                "passed_runs": 1,
                                "pass_rate": 0.33,
                                "failure_counts": {"provider_timeout": 3},
                            }
                        },
                    }
                )
            )
            rep_healthy = maintain_model_slots(req)
            self.assertEqual(rep_healthy["proposals"], [])
            self.assertEqual(
                rep_healthy["suppressed_proposals"][0]["reason"], "recent_healthy_passes"
            )

            fpath.write_text(
                json.dumps(
                    {
                        "snapshot_at_utc": recent_ts,
                        "slot_outcomes": {
                            f"{slot_id}[synth/bad-404]": {
                                "model_id": slot_id,
                                "last_http_status": 404,
                                "failure_counts": {"model_unavailable": 4},
                            },
                            slot_id: {
                                "model_id": slot_id,
                                "fault_class": "SKIPPED_BY_MODALITY",
                                "last_error_reason": "requires a non-empty 'tools' array",
                                "failure_counts": {"model_unavailable": 4},
                            },
                        },
                    }
                )
            )
            self.assertEqual(maintain_model_slots(req)["proposals"], [])

    def test_rolling_timeout_adaptation_scales_timeout_and_concurrency(self) -> None:
        clock = _SynthClock(50_000.0)
        slot = _synth_slot("synth-slot-slow", timeout_seconds=30)
        admission = TelemetryAdmissionController(clock=clock)
        for ms, to in ((20_000, False), (28_000, True), (32_000, True), (25_000, False)):
            admission.record_outcome(slot, latency_ms=ms, succeeded=not to, timed_out=to)
        dec = admission.admit(slot, base_timeout_seconds=30.0, base_concurrency=4)
        self.assertTrue(dec.admitted)
        assert dec.recommended_timeout_seconds is not None
        self.assertGreater(dec.recommended_timeout_seconds, 30.0)
        self.assertEqual(dec.recommended_concurrency, 2)


if __name__ == "__main__":
    unittest.main()
