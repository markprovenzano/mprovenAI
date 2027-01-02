"""Synthetic tests for persistent 429 cooldowns, pool concurrency=1, and --verifier-bias CLI."""

from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters.contracts import ModelInvocationRequest
from adapters.eval_parts.cli import main as eval_sweep_main
from adapters.eval_parts.execution.jobs import run_scheduled_jobs
from adapters.eval_parts.execution.pool_constraints import (
    is_quota_constrained_slot,
    slot_pool_key,
)
from adapters.eval_parts.scheduling.exploration import plan_exploration_rotation
from adapters.quota_parts.buckets import derive_bucket_key, derive_pool_key
from adapters.quota_parts.governor import QuotaGovernor
from adapters.quota_parts.headers import DAILY_QUOTA_CAP_SCOPE, DAILY_QUOTA_COOLDOWN_SECONDS
from adapters.quota_parts.integration import execute_governed_http
from adapters.quota_parts.policy import AimdPolicy
from adapters.transport_parts.constants import HttpTransportResponse

from mprovenAI.harness.gates import negative_framing_detector


def _synth_cloud_slot(model_id: str, **overrides: Any) -> dict[str, Any]:
    return {
        "model_id": model_id,
        "provider": "synth-prov-alpha",
        "adapter_type": "openai_compatible",
        "endpoint_url": "https://synth-alpha.invalid/v1",
        "upstream_model": "synth-base-a",
        "api_path": "/chat/completions",
        "health_paths": ["/models"],
        "secret_ref": "secret://local_env/workspace/synth_key",
        "fallback_chain": [],
        "context_window": 32768,
        "max_output_tokens": 2048,
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "latency_p95_ms": 900,
        "tier": "balanced",
        "privacy_tier": "cloud_zero_retention",
        "rpm_limit": 20,
        "tpm_limit": 100000,
        "timeout_seconds": 60,
        "status": "active",
        **overrides,
    }


def _ok_report(tag: str) -> dict[str, Any]:
    verdict = {
        "verdict": "approved",
        "agreed": True,
        "mismatches": [],
        "unverified_claims": [],
        "scope_violations": [],
        "blocking_gate_ids": [],
        "confidence": 0.95,
        "plain_english_summary": "Verified clean.",
    }
    return {
        "status": "ok",
        "agreement_status": "agreed",
        "drafter": {"status": "ok", "upstream_model": tag, "latency_ms": 40},
        "mismatch_checker": {"status": "ok", "parsed_json": verdict},
        "gates": {"passed": True},
        "metrics": {"total_latency_ms": 40},
        "rl_trajectory_record": {"reward_signal": 1.0},
    }


class TestPersistent429AndConstrainedDiscoveryConcurrency(unittest.TestCase):
    """Verify escalating persistent 429 cooldowns and concurrency=1 on constrained pools."""

    def test_repeated_429_and_daily_free_tier_limits_persist_across_reloads(self) -> None:
        now_box = [10_000.0]
        policy = AimdPolicy(1, 0.5, 1, 4, 30, ("retry-after", "x-ratelimit-*"))
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "quota.json"
            gov = QuotaGovernor(policy, state_path=state_path, clock=lambda: now_box[0])
            bkey = derive_bucket_key(
                provider="synth-free",
                endpoint_url="https://free.invalid/v1",
                secret_ref="secret://local_env/workspace/k",
                quota_bucket_key=None,
            )
            pkey = derive_pool_key(
                provider="synth-free",
                endpoint_url="https://free.invalid/v1",
                secret_ref="secret://local_env/workspace/k",
                quota_pool_key="synth-free:shared",
            )
            for expected in (30.0, 120.0, 480.0):
                gov.record_pressure(
                    bkey,
                    {"quota_source": "catalog_fallback"},
                    rpm_limit=20,
                    tpm_limit=10000,
                    pool_key=pkey,
                )
                self.assertEqual(gov.peek_cooldown_seconds(bkey, pool_key=pkey), expected)

            reloaded = QuotaGovernor(policy, state_path=state_path, clock=lambda: now_box[0])
            self.assertEqual(reloaded.peek_cooldown_seconds(bkey, pool_key=pkey), 480.0)

            now_box[0] += 600.0
            req = ModelInvocationRequest(
                model_id="synth-free-slot",
                adapter_type="openai_compatible",
                projected_slice={"phase": "INIT"},
                projected_prompt="{}",
                endpoint_url="https://free.invalid/v1",
                provider="synth-free",
                secret_ref="secret://local_env/workspace/k",
                quota_pool_key="synth-free:shared",
                rpm_limit=20,
                tpm_limit=10000,
            )
            execute_governed_http(
                req,
                lambda: HttpTransportResponse(
                    429,
                    json.dumps({"error": {"message": "Free-tier daily limit exceeded (RPD cap)"}}),
                    {},
                    15,
                ),
                governor=reloaded,
            )
            after_daily = QuotaGovernor(policy, state_path=state_path, clock=lambda: now_box[0])
            self.assertGreaterEqual(
                after_daily.peek_cooldown_seconds(bkey, pool_key=pkey),
                DAILY_QUOTA_COOLDOWN_SECONDS,
            )
            pool_row = next(p for p in after_daily.status()["pools"] if p["pool_key"] == pkey)
            self.assertEqual(pool_row["quota_cap_scope"], DAILY_QUOTA_CAP_SCOPE)

    def test_discovery_and_variant_concurrency_capped_to_one_on_constrained_pools(self) -> None:
        free_slot = _synth_cloud_slot(
            "synth-free-slot",
            provider="synth-free-prov",
            endpoint_url="https://free.invalid/v1",
            upstream_model="synth/base-free",
            quota_pool_key="synth-free:shared",
            cost_per_1m_input=0.0,
            cost_per_1m_output=0.0,
            rpm_limit=20,
        )
        paid_slot = _synth_cloud_slot(
            "synth-paid-slot",
            provider="synth-paid-prov",
            endpoint_url="https://paid.invalid/v1",
            upstream_model="synth/base-paid",
            cost_per_1m_input=1.5,
            cost_per_1m_output=3.0,
            rpm_limit=120,
            quota_policy={"monthly_budget_usd": 50.0, "daily_request_limit": 10000},
        )
        self.assertTrue(is_quota_constrained_slot(free_slot))
        self.assertFalse(is_quota_constrained_slot(paid_slot))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_path = root / "ledger" / "provider_models_cache.json"
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "providers": {
                            "synth-free-prov|https://free.invalid/v1": {
                                "provider": "synth-free-prov",
                                "endpoint_url": "https://free.invalid/v1",
                                "reachable": True,
                                "discovered_models": [
                                    "synth/base-free",
                                    "synth/free-cand-1",
                                    "synth/free-cand-2",
                                    "synth/free-cand-3",
                                ],
                            },
                            "synth-paid-prov|https://paid.invalid/v1": {
                                "provider": "synth-paid-prov",
                                "endpoint_url": "https://paid.invalid/v1",
                                "reachable": True,
                                "discovered_models": [
                                    "synth/base-paid",
                                    "synth/paid-cand-1",
                                    "synth/paid-cand-2",
                                ],
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            plan = plan_exploration_rotation(
                {"models": [free_slot, paid_slot]},
                ["synth-free-slot", "synth-paid-slot"],
                established_count=4,
                split_spec="50/50/0",
                max_candidates=4,
                workspace_root=root,
                provider_cache_path=cache_path,
                explore_state_path=root / "ledger" / "explore_state.json",
                quota_state={},
                now=1_000.0,
            )
            free_picks = [v for v in plan["explore_variants"] if v["provider"] == "synth-free-prov"]
            paid_picks = [v for v in plan["explore_variants"] if v["provider"] == "synth-paid-prov"]
            self.assertEqual(len(free_picks), 1)
            self.assertEqual(len(paid_picks), 2)
            self.assertEqual(plan["constrained_pool_concurrency_cap"], 1)
            self.assertIn("synth-free-prov", plan["constrained_providers"])

            gov = QuotaGovernor(AimdPolicy(1, 0.5, 1, 4, 30, ()), state_path=root / "quota.json")
            in_flight, peak_in_flight, lock = 0, 0, threading.Lock()

            def fake_loop(_p: str, _i: str, **_kw: Any) -> dict[str, Any]:
                nonlocal in_flight, peak_in_flight
                with lock:
                    in_flight += 1
                    peak_in_flight = max(peak_in_flight, in_flight)
                time.sleep(0.05)
                with lock:
                    in_flight -= 1
                return _ok_report("synth/free-cand-1")

            jobs = [
                {
                    "pass_index": 1,
                    "tested_role": "drafter",
                    "slot_id": "synth-free-slot",
                    "display_slot_id": f"synth-free-slot[synth/free-cand-{i}]",
                    "upstream_model_override": f"synth/free-cand-{i}",
                    "is_exploration_variant": True,
                    "checker_slot_id": "synth-paid-slot",
                    "case": {
                        "case_id": f"synth-c{i}",
                        "step_name": f"synth_step_{i}",
                        "prompt": "p",
                        "input_text": "i",
                        "checker_prompt": "cp",
                    },
                }
                for i in (1, 2, 3)
            ]
            ctx: dict[str, Any] = {
                "local_slot_set": set(),
                "models_catalog": {"models": [free_slot, paid_slot]},
                "backends": {},
                "preferred_secret_backend": None,
                "gate_loop_runner": fake_loop,
                "custom_gate_loop_runner": True,
                "trajectory_log_path": None,
                "catalogs_dir": None,
                "discovery": {"scope": "cloud"},
                "budget_tracker": None,
                "quota_governor": gov,
                "rotate_checker": False,
                "shared_loop_kwargs": {},
            }
            run_scheduled_jobs(jobs, ctx=ctx, max_concurrency=4)
            self.assertEqual(peak_in_flight, 1)
            pkey = slot_pool_key(free_slot)
            for _ in range(3):
                gov.record_success(
                    "synth-b",
                    {"quota_source": "catalog_fallback"},
                    rpm_limit=20,
                    tpm_limit=10000,
                    pool_key=pkey,
                )
            pool_row = next(p for p in gov.status()["pools"] if p["pool_key"] == pkey)
            self.assertEqual(pool_row["concurrency"], 1)


class TestStandaloneVerifierBiasCli(unittest.TestCase):
    """Verify --verifier-bias reads ledger/eval_traces.jsonl cleanly without --digest-only."""

    def test_standalone_verifier_bias_reads_default_jsonl_and_handles_missing_file(self) -> None:
        traces = [
            {
                "selected_model_id": "synth-slot-a",
                "step_name": "eval_benchmark_case_1",
                "status": "reviewed",
                "output_tokens": 40,
                "checker_evaluation": {
                    "drafter_model_id": "synth-slot-a",
                    "checker_model_id": "synth-slot-b",
                    "agreement_status": "agreed",
                    "gate_passed": True,
                },
            },
            {
                "selected_model_id": "synth-slot-b",
                "step_name": "eval_benchmark_case_1",
                "status": "reviewed",
                "output_tokens": 45,
                "checker_evaluation": {
                    "drafter_model_id": "synth-slot-b",
                    "checker_model_id": "synth-slot-a",
                    "agreement_status": "agreed",
                    "gate_passed": True,
                },
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            trace_file = Path(tmp) / "eval_traces.jsonl"
            trace_file.write_text(
                "\n".join(json.dumps(row) for row in traces) + "\n", encoding="utf-8"
            )
            with patch.dict(os.environ, {"MPROVEN_EVAL_TRACE_PATH": str(trace_file)}, clear=False):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = eval_sweep_main(["--verifier-bias", "--json"])
                self.assertEqual(rc, 0)
                payload = json.loads(buf.getvalue())
                self.assertEqual(payload["mode"], "verifier_bias_audit")
                self.assertEqual(payload["source_path"], str(trace_file))
                self.assertEqual(payload["verifier_bias"]["sample_count"], 2)
                self.assertEqual(payload["verifier_bias"]["position_swap_pairs"], 1)
                self.assertFalse(payload["catalogs_mutated"])

                text_buf = io.StringIO()
                with redirect_stdout(text_buf):
                    rc_text = eval_sweep_main(["--verifier-bias"])
                self.assertEqual(rc_text, 0)
                self.assertIn("Verifier bias:", text_buf.getvalue())
                self.assertEqual(negative_framing_detector(text_buf.getvalue()), [])

            missing = Path(tmp) / "absent_traces.jsonl"
            with patch.dict(os.environ, {"MPROVEN_EVAL_TRACE_PATH": str(missing)}, clear=False):
                miss_buf = io.StringIO()
                with redirect_stdout(miss_buf):
                    rc_miss = eval_sweep_main(["--verifier-bias"])
                self.assertEqual(rc_miss, 1)
                self.assertIn("Recorded eval traces file not found", miss_buf.getvalue())
                self.assertEqual(negative_framing_detector(miss_buf.getvalue()), [])


if __name__ == "__main__":
    unittest.main()
