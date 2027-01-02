"""Synthetic tests for daemon timeout, trickle pacing, VRAM residency, and coverage targeting."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from adapters.analytics_parts.backend import connect_warehouse
from adapters.analytics_parts.project import project_eval_analytics
from adapters.eval_parts.execution.job_guards import enrich_trajectory_for_case
from adapters.eval_parts.execution.runner import run_eval_sweep
from adapters.eval_parts.execution.runtime_policy import (
    load_coverage_targeting_policy,
    load_eval_runtime_policy,
)
from adapters.eval_parts.execution.slow_lane import (
    invoke_with_job_timeout,
    record_slot_timeout_cooldown,
)
from adapters.eval_parts.faults.infra_faults import check_job_pool_cooldown
from adapters.eval_parts.scheduling.coverage import (
    CellCoverage,
    CoverageSnapshot,
    load_eval_coverage,
)
from adapters.eval_parts.scheduling.exploration import plan_exploration_rotation
from adapters.eval_parts.scheduling.local_schedule import (
    group_local_jobs_by_model,
    mark_local_cold_load_jobs,
    probe_loaded_local_models,
)
from adapters.eval_parts.scheduling.targeting import (
    apply_coverage_targeting_to_jobs,
    resolve_targeting_mode,
)
from adapters.eval_parts.scoring.digest import summarize_sweep_results
from adapters.eval_parts.scoring.metrics import extract_run_metric
from adapters.eval_parts.scoring.scoreboard import format_actionable_scoreboard
from adapters.quota_parts.buckets import derive_bucket_key, derive_pool_key
from adapters.quota_parts.governor import QuotaGovernor
from adapters.quota_parts.policy import AimdPolicy, load_active_aimd_policy
from adapters.quota_parts.trickle import compute_trickle_interval_seconds
from adapters.transport_parts.constants import HttpTransportResponse

from mprovenAI.harness.code_check_rules.policy_cap_gate import uncataloged_policy_cap_check
from mprovenAI.harness.gates import negative_framing_detector
from mprovenAI.harness.validate import load_schema, validate_payload


class _SynthClock:
    def __init__(self, now: float = 5_000.0) -> None:
        self.now = now
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        delay = max(0.0, float(seconds))
        self.slept.append(delay)
        self.now += delay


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


def _synth_local_slot(model_id: str, upstream: str = "synth-tag-a") -> dict[str, Any]:
    return _synth_cloud_slot(
        model_id,
        provider="local_gpu",
        adapter_type="ollama",
        endpoint_url="http://localhost:11434/v1",
        upstream_model=upstream,
        secret_ref=None,
        privacy_tier="local_only",
        rpm_limit=0,
        tpm_limit=0,
        timeout_seconds=120,
    )


def _ok_report(tag: str, latency_ms: int = 80) -> dict[str, Any]:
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
        "drafter": {"status": "ok", "upstream_model": tag, "latency_ms": latency_ms},
        "mismatch_checker": {"status": "ok", "parsed_json": verdict},
        "gates": {"passed": True},
        "metrics": {"total_latency_ms": latency_ms},
        "rl_trajectory_record": {
            "harness_id": "dev",
            "step_name": "eval_synth",
            "phase_before": "INIT",
            "phase_after": "REVIEW",
            "status": "reviewed",
            "reward_signal": 1.0,
            "goal_complexity": "standard",
            "latency_ms": latency_ms,
        },
    }


class TestDaemonTimeoutAndSkipAttribution(unittest.TestCase):
    """Verify daemon-thread timeout returns fast and separates slot timeout from pool 429 skips."""

    def test_daemon_timeout_returns_promptly_without_non_daemon_leak(self) -> None:
        release = threading.Event()
        seen_daemon: list[bool] = []

        def stuck() -> dict[str, Any]:
            seen_daemon.append(threading.current_thread().daemon)
            release.wait(timeout=5.0)
            return {"status": "ok"}

        started = time.monotonic()
        result, timed_out, elapsed_ms = invoke_with_job_timeout(stuck, timeout_seconds=0.05)
        wall = time.monotonic() - started
        release.set()
        self.assertIsNone(result)
        self.assertTrue(timed_out)
        self.assertGreaterEqual(elapsed_ms, 1)
        self.assertLess(wall, 1.0)
        self.assertEqual(seen_daemon, [True])

    def test_slot_timeout_cooling_stays_separate_from_pool_429_cooling(self) -> None:
        clock = _SynthClock()
        policy = AimdPolicy(1, 0.5, 1, 4, 30, ("retry-after", "x-ratelimit-*"))
        slot_timeout = _synth_cloud_slot("synth-slot-timeout", endpoint_url="https://to.invalid/v1")
        slot_429 = _synth_cloud_slot("synth-slot-429", endpoint_url="https://rl.invalid/v1")
        with tempfile.TemporaryDirectory() as tmp:
            gov = QuotaGovernor(policy, state_path=Path(tmp) / "quota.json", clock=clock)
            ctx: dict[str, Any] = {
                "local_slot_set": set(),
                "models_catalog": {"models": [slot_timeout, slot_429]},
                "quota_governor": gov,
                "cooldown_skip_threshold_seconds": 5.0,
            }
            first_backoff = record_slot_timeout_cooldown(
                "synth-slot-timeout", None, ctx, observed_latency_ms=12_000.0
            )
            self.assertEqual(first_backoff, 0.0)
            second_backoff = record_slot_timeout_cooldown(
                "synth-slot-timeout", None, ctx, observed_latency_ms=12_000.0
            )
            self.assertGreater(second_backoff, 5.0)
            job_to = {
                "pass_index": 1,
                "slot_id": "synth-slot-timeout",
                "display_slot_id": "synth-slot-timeout",
                "checker_slot_id": "synth-slot-429",
                "case": {"case_id": "synth-c1", "step_name": "synth_s1"},
            }
            skip_to = check_job_pool_cooldown(job_to, "synth-slot-timeout", None, ctx)
            assert skip_to is not None
            self.assertEqual(skip_to["failure_reason"], "skipped_slot_timeout_cooling")
            self.assertEqual(skip_to["fault_class"], "SKIPPED_SLOT_TIMEOUT_COOLING")
            self.assertFalse(skip_to["skipped_pool_cooling"])
            self.assertTrue(skip_to["skipped_slot_timeout_cooling"])

            bkey = derive_bucket_key(
                provider=str(slot_429["provider"]),
                endpoint_url=str(slot_429["endpoint_url"]),
                secret_ref=str(slot_429["secret_ref"]),
                quota_bucket_key=None,
            )
            pkey = derive_pool_key(
                provider=str(slot_429["provider"]),
                endpoint_url=str(slot_429["endpoint_url"]),
                secret_ref=str(slot_429["secret_ref"]),
                quota_pool_key=None,
            )
            gov.record_pressure(
                bkey,
                {"quota_source": "provider_header", "retry_after_seconds": 40},
                rpm_limit=20,
                tpm_limit=10000,
                pool_key=pkey,
            )
            job_rl = {**job_to, "slot_id": "synth-slot-429", "display_slot_id": "synth-slot-429"}
            skip_rl = check_job_pool_cooldown(job_rl, "synth-slot-429", None, ctx)
            assert skip_rl is not None
            self.assertEqual(skip_rl["failure_reason"], "skipped_pool_cooling")
            self.assertEqual(skip_rl["fault_class"], "SKIPPED_POOL_COOLING")

            summary = summarize_sweep_results([skip_to, skip_rl])
            card = format_actionable_scoreboard(
                {"elapsed_ms": 50, "runs": [skip_to, skip_rl], "summary": summary}
            )
            self.assertIn("[TIMEOUT_COOLING] synth-slot-timeout:", card)
            self.assertNotIn("synth-slot-timeout: skipped 1 call(s) while shared pool", card)
            self.assertIn("[COOLING_SKIPPED] synth-slot-429:", card)
            self.assertEqual(negative_framing_detector(card), [])


class TestDynamicTrickleCatalogPoliciesAndAstGate(unittest.TestCase):
    """Verify header/catalog trickle pacing, catalog policy loading, and AST cap gate."""

    def test_dynamic_trickle_spacing_from_headers_and_catalog_ceilings(self) -> None:
        clock = _SynthClock(2_000.0)
        pol = load_active_aimd_policy()
        assert pol is not None
        self.assertGreater(pol.sweep_cooldown_skip_seconds, 0)
        self.assertGreater(pol.tight_rpm_threshold, 0)
        # Open headroom with zero pressure incurs zero preemptive trickle delay.
        self.assertEqual(compute_trickle_interval_seconds(pol, rpm_limit=20, now=clock.now), 0.0)
        # Low header headroom triggers smooth trickle spacing dynamically.
        header_gap = compute_trickle_interval_seconds(
            pol,
            observation={"remaining_requests": 2, "limit_requests": 20, "reset_value": 10},
            now=clock.now,
        )
        self.assertEqual(header_gap, 5.0)

        with tempfile.TemporaryDirectory() as tmp:
            gov = QuotaGovernor(
                pol, state_path=Path(tmp) / "quota.json", clock=clock, sleeper=clock.sleep
            )
            gov.acquire("synth-b", rpm_limit=20, tpm_limit=10000, daily_request_limit=500)
            gov.record_success(
                "synth-b",
                {
                    "quota_source": "provider_header",
                    "remaining_requests": 2,
                    "limit_requests": 20,
                    "reset_value": 10,
                },
                rpm_limit=20,
                tpm_limit=10000,
                daily_request_limit=500,
            )
            gov.release("synth-b")
            self.assertEqual(clock.slept, [])
            gov.acquire("synth-b", rpm_limit=20, tpm_limit=10000, daily_request_limit=500)
            gov.release("synth-b")
            gov.acquire("synth-b", rpm_limit=20, tpm_limit=10000, daily_request_limit=500)
            gov.release("synth-b")
            self.assertEqual(len(clock.slept), 1)
            self.assertGreaterEqual(clock.slept[0], 5.0)

    def test_declarative_catalog_policies_and_ast_policy_cap_gate(self) -> None:
        rt_pol = load_eval_runtime_policy()
        cov_pol = load_coverage_targeting_policy()
        self.assertGreater(rt_pol.local_cold_load_timeout_seconds, 0)
        self.assertGreater(cov_pol.proven_min_samples, 0)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapters_dir = root / "adapters"
            adapters_dir.mkdir(parents=True, exist_ok=True)
            bad = adapters_dir / "synth_bad_caps.py"
            bad.write_text(
                "SYNTH_POOL_CONCURRENCY = 1\n"
                "SYNTH_RPM_CEILING = 30\n"
                "SYNTH_SAFE_TIMEOUT_SECONDS = 5  # safety-invariant: bounded probe\n"
                "SYNTH_DYNAMIC_CAP = int(len('abc'))\n",
                encoding="utf-8",
            )
            hits = uncataloged_policy_cap_check([bad], base_dir=root)
            self.assertEqual(len(hits), 2)
            joined = "\n".join(hits)
            self.assertIn("SYNTH_POOL_CONCURRENCY", joined)
            self.assertIn("SYNTH_RPM_CEILING", joined)
            self.assertNotIn("SYNTH_SAFE_TIMEOUT_SECONDS", joined)
            self.assertNotIn("SYNTH_DYNAMIC_CAP", joined)


class TestLocalVramResidencyAndWarehouseProjection(unittest.TestCase):
    """Verify Ollama /api/ps preloaded_warm vs cold_load tracking and warehouse P50 columns."""

    def test_ollama_ps_probe_and_fallback_plus_warehouse_warm_cold_p50(self) -> None:
        def ok_ps_probe(url: str, _h: Any, _t: int) -> HttpTransportResponse:
            self.assertTrue(url.endswith("/api/ps"))
            return HttpTransportResponse(
                200, json.dumps({"models": [{"name": "synth-tag-warm:latest"}]}), {}, 4
            )

        def fail_ps_probe(_u: str, _h: Any, _t: int) -> HttpTransportResponse:
            return HttpTransportResponse(503, "offline", {}, 2)

        loaded = probe_loaded_local_models("http://localhost:11434/v1", probe_transport=ok_ps_probe)
        self.assertEqual(loaded, {"synth-tag-warm:latest"})
        self.assertIsNone(
            probe_loaded_local_models("http://localhost:11434/v1", probe_transport=fail_ps_probe)
        )

        jobs = [
            {
                "pass_index": 1,
                "slot_id": "synth-local",
                "display_slot_id": "synth-local",
                "upstream_model_override": "synth-tag-warm",
                "checker_slot_id": "synth-local",
                "tested_role": "drafter",
                "case": {"case_id": "synth-c1", "step_name": "eval_synth_1"},
            },
            {
                "pass_index": 1,
                "slot_id": "synth-local",
                "display_slot_id": "synth-local[synth-tag-cold]",
                "upstream_model_override": "synth-tag-cold",
                "checker_slot_id": "synth-local",
                "tested_role": "drafter",
                "case": {"case_id": "synth-c2", "step_name": "eval_synth_2"},
            },
        ]
        tagged = mark_local_cold_load_jobs(
            jobs, local_slots={"synth-local"}, preloaded_models=loaded
        )
        self.assertEqual(tagged[0]["local_load_state"], "preloaded_warm")
        self.assertFalse(tagged[0]["local_cold_load"])
        self.assertEqual(tagged[1]["local_load_state"], "cold_load")
        self.assertTrue(tagged[1]["local_cold_load"])

        # End-to-end metrics, trajectory schema validation, and warehouse projection.
        warm_job = {
            **tagged[0],
            "upstream_model_override": "synth-tag-cold",
            "display_slot_id": "synth-local",
        }
        cold_job = {**tagged[1], "display_slot_id": "synth-local"}
        m_cold = extract_run_metric(cold_job, _ok_report("synth-tag-cold", 12_000))
        m_warm = extract_run_metric(warm_job, _ok_report("synth-tag-cold", 400))
        summary = summarize_sweep_results([m_cold, m_warm])
        stats = summary["by_slot"]["synth-local"]
        self.assertEqual(stats["warm_runs"], 1)
        self.assertEqual(stats["warm_p50_ms"], 400.0)
        self.assertEqual(stats["cold_load_runs"], 1)
        self.assertEqual(stats["cold_load_p50_ms"], 12000.0)
        self.assertEqual(stats["cold_load_overhead_ms"], 11600.0)
        self.assertEqual(m_cold["cold_load_overhead_ms"], 11600)

        traj_schema = load_schema(Path("catalogs/schemas/rl_trajectory_record.json"))
        t_cold = enrich_trajectory_for_case(
            _ok_report("synth-tag-cold", 12_000)["rl_trajectory_record"],
            cold_job["case"],
            m_cold,
        )
        t_cold["selected_model_id"] = "synth-local"
        t_cold["version_provenance"] = {
            "prompt_template_hash": "abc",
            "model_slot_id": "synth-local",
            "upstream_model": "synth-tag-cold",
            "dataset_revision": "r1",
            "case_id": "synth-c1",
            "suite_id": "eval",
            "split": "dev",
        }
        t_warm = enrich_trajectory_for_case(
            _ok_report("synth-tag-cold", 400)["rl_trajectory_record"],
            warm_job["case"],
            m_warm,
        )
        t_warm["selected_model_id"] = "synth-local"
        t_warm["version_provenance"] = {**t_cold["version_provenance"], "case_id": "synth-c2"}
        self.assertEqual(validate_payload(t_cold, traj_schema), [])
        self.assertEqual(validate_payload(t_warm, traj_schema), [])

        with tempfile.TemporaryDirectory() as tmp:
            trace_file = Path(tmp) / "traces.jsonl"
            db_file = Path(tmp) / "warehouse.sqlite"
            trace_file.write_text(
                json.dumps(t_cold) + "\n" + json.dumps(t_warm) + "\n", encoding="utf-8"
            )
            proj = project_eval_analytics(trajectory_input=trace_file, analytics_db=db_file)
            self.assertEqual(proj["rows_ingested"], 2)
            conn = connect_warehouse(db_file)
            try:
                row = conn.fetchone(
                    "SELECT warm_runs, cold_load_runs, warm_p50_ms, cold_load_p50_ms "
                    "FROM v_model_behavior_dossier WHERE slot_id = 'synth-local'"
                )
            finally:
                conn.close()
            assert row is not None
            self.assertEqual((row[0], row[1], float(row[2]), float(row[3])), (1, 1, 400.0, 12000.0))


class TestCoverageAndWeaknessTargetedScheduling(unittest.TestCase):
    """Verify least-sampled local ordering, weakness prioritization, and proven throttling."""

    def test_least_sampled_local_tag_runs_ahead_of_alphabetically_earlier_tag(self) -> None:
        jobs = [
            {
                "pass_index": 1,
                "slot_id": "synth-local",
                "upstream_model_override": tag,
                "display_slot_id": f"synth-local[{tag}]",
                "checker_slot_id": "synth-local",
                "tested_role": "drafter",
                "case": {"case_id": f"synth-c{i}", "step_name": f"synth_{i}"},
            }
            for i in (1, 2)
            for tag in ("synth-tag-alpha", "synth-tag-zeta")
        ]
        _, grouped = group_local_jobs_by_model(
            jobs,
            local_slots={"synth-local"},
            sample_counts={
                ("synth-local", "synth-tag-alpha"): 10,
                ("synth-local", "synth-tag-zeta"): 0,
            },
        )
        order = [str(j["upstream_model_override"]) for j in grouped]
        self.assertEqual(
            order, ["synth-tag-zeta", "synth-tag-zeta", "synth-tag-alpha", "synth-tag-alpha"]
        )

    def test_coverage_mode_prioritizes_weak_and_undersampled_while_throttling_proven(self) -> None:
        self.assertEqual(resolve_targeting_mode(None, has_history=True), "coverage")
        self.assertEqual(resolve_targeting_mode(None, has_history=False), "uniform")
        self.assertEqual(
            resolve_targeting_mode(None, has_history=True, explicit_slots=["synth-a"]), "uniform"
        )
        self.assertEqual(
            resolve_targeting_mode("coverage", has_history=True, explicit_slots=["synth-a"]),
            "coverage",
        )

        cov = CoverageSnapshot(
            source="eval_traces",
            has_history=True,
            model_counts={("synth-proven", "synth-p"): 12, ("synth-weak", "synth-w"): 4},
            cell_stats={
                ("synth-proven", "synth-p", "", ""): CellCoverage(samples=12, passed=12),
                ("synth-weak", "synth-w", "", "skill-cal"): CellCoverage(
                    samples=4, passed=2, rubber_stamps=2, needs_calibration=True
                ),
            },
            slot_stats={
                "synth-proven": CellCoverage(samples=12, passed=12),
                "synth-weak": CellCoverage(samples=4, passed=2, needs_calibration=True),
            },
        )
        jobs = [
            {
                "pass_index": 1,
                "slot_id": "synth-proven",
                "display_slot_id": "synth-proven",
                "case": {"case_id": f"c-p-{i}", "role_id": None, "skill_id": None},
            }
            for i in (1, 2, 3)
        ] + [
            {
                "pass_index": 1,
                "slot_id": "synth-weak",
                "display_slot_id": "synth-weak",
                "case": {"case_id": "c-w-1", "role_id": None, "skill_id": "skill-cal"},
            },
            {
                "pass_index": 1,
                "slot_id": "synth-fresh",
                "display_slot_id": "synth-fresh",
                "case": {"case_id": "c-f-1", "role_id": None, "skill_id": None},
            },
        ]
        discovery = {
            "slot_upstream_models": {
                "synth-proven": "synth-p",
                "synth-weak": "synth-w",
                "synth-fresh": "synth-f",
            }
        }
        targeted, meta = apply_coverage_targeting_to_jobs(
            jobs, coverage=cov, discovery=discovery, mode="coverage"
        )
        self.assertEqual(meta["mode"], "coverage")
        self.assertEqual(meta["proven_throttled_jobs"], 2)
        self.assertEqual(
            [j["slot_id"] for j in targeted], ["synth-weak", "synth-fresh", "synth-proven"]
        )
        self.assertFalse(meta["catalogs_mutated"])

    def test_coverage_reader_fallbacks_and_exploration_shift_for_proven_slots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fb_path = root / "routing_feedback.json"
            fb_path.write_text(
                json.dumps(
                    {
                        "slot_outcomes": {
                            "synth-paid": {
                                "sample_count": 10,
                                "pass_rate": 1.0,
                                "upstream_model": "synth/base-paid",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            cov = load_eval_coverage(routing_feedback_path=fb_path)
            self.assertTrue(cov.has_history)
            self.assertEqual(cov.source, "routing_feedback")
            self.assertEqual(cov.model_sample_count("synth-paid", "synth/base-paid"), 10)

            cache_path = root / "ledger" / "provider_models_cache.json"
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "providers": {
                            "synth-paid-prov|https://paid.invalid/v1": {
                                "provider": "synth-paid-prov",
                                "endpoint_url": "https://paid.invalid/v1",
                                "reachable": True,
                                "discovered_models": [
                                    "synth/base-paid",
                                    "synth/cand-already-tested",
                                    "synth/cand-zero-sample-1",
                                    "synth/cand-zero-sample-2",
                                ],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            cov.model_counts[("synth-paid", "synth/cand-already-tested")] = 5
            paid_slot = _synth_cloud_slot(
                "synth-paid",
                provider="synth-paid-prov",
                endpoint_url="https://paid.invalid/v1",
                upstream_model="synth/base-paid",
                rpm_limit=120,
                quota_policy={"monthly_budget_usd": 50.0, "daily_request_limit": 10000},
            )
            plan = plan_exploration_rotation(
                {"models": [paid_slot]},
                ["synth-paid"],
                established_count=1,
                split_spec="80/15/5",
                max_candidates=3,
                workspace_root=root,
                provider_cache_path=cache_path,
                explore_state_path=root / "ledger" / "explore_state.json",
                quota_state={},
                coverage=cov,
                targeting_mode="coverage",
                established_slots=["synth-paid"],
                slot_upstreams={"synth-paid": "synth/base-paid"},
                now=1_000.0,
            )
            picked = [v["upstream_model"] for v in plan["explore_variants"]]
            self.assertEqual(picked, ["synth/cand-zero-sample-1", "synth/cand-zero-sample-2"])
            self.assertFalse(plan["catalogs_mutated"])

    def test_run_eval_sweep_local_coverage_order_and_live_vram_residency(self) -> None:
        models = {"models": [_synth_local_slot("synth-local-gpu", "synth-tag-alpha")]}
        seen: list[str] = []

        def fake_doctor(*_a: Any, **_k: Any) -> dict[str, Any]:
            return {
                "status": "ready_local_only",
                "ready_local_slots": ["synth-local-gpu"],
                "ready_cloud_slots": [],
                "paused_slots": [],
                "discovered_local_models": ["synth-tag-alpha", "synth-tag-zeta"],
                "resolved_local_models": {"synth-local-gpu": "synth-tag-alpha"},
                "resolved_local_endpoints": {"synth-local-gpu": "http://localhost:11434/v1"},
                "local_runtimes": [
                    {
                        "adapter_type": "ollama",
                        "slot_ids": ["synth-local-gpu"],
                        "endpoint_url": "http://localhost:11434/v1",
                        "reachable": True,
                        "installed_models": ["synth-tag-alpha", "synth-tag-zeta"],
                        "loaded_models": ["synth-tag-zeta"],
                    }
                ],
                "slot_diagnostics": [],
                "usage_snapshot": None,
            }

        def fake_ps_probe(url: str, _h: Any, _t: int) -> HttpTransportResponse:
            if url.endswith("/api/ps"):
                return HttpTransportResponse(
                    200, json.dumps({"models": [{"name": "synth-tag-zeta"}]}), {}, 2
                )
            return HttpTransportResponse(404, "", {}, 1)

        def fake_loop(_p: str, _i: str, **kw: Any) -> dict[str, Any]:
            tag = str(
                (kw.get("drafter_overrides") or {}).get("upstream_model") or "synth-tag-alpha"
            )
            seen.append(tag)
            return _ok_report(tag, 100 if tag == "synth-tag-zeta" else 4000)

        cov = CoverageSnapshot(
            source="analytics_db",
            has_history=True,
            model_counts={("synth-local-gpu", "synth-tag-alpha"): 8},
            tag_counts={"synth-tag-alpha": 8},
            cell_stats={
                ("synth-local-gpu", "synth-tag-alpha", "", ""): CellCoverage(samples=8, passed=8)
            },
            slot_stats={"synth-local-gpu": CellCoverage(samples=8, passed=8)},
        )
        report = run_eval_sweep(
            scope="local",
            passes=1,
            max_cases=2,
            include_roles=True,
            models_catalog=models,
            secrets_catalog={"adapters": []},
            roles_catalog={
                "roles": [{"role_id": "synth-r1", "role_name": "R1", "description": "d"}]
            },
            doctor_runner=fake_doctor,
            gate_loop_runner=fake_loop,
            probe_transport=fake_ps_probe,
            coverage_snapshot=cov,
            targeting="coverage",
        )
        self.assertEqual(report["targeting"]["mode"], "coverage")
        self.assertEqual(seen[:2], ["synth-tag-zeta", "synth-tag-zeta"])
        self.assertEqual(seen[2:], ["synth-tag-alpha"])
        self.assertFalse(report["catalogs_mutated"])
        zeta_runs = [r for r in report["runs"] if r.get("upstream_model") == "synth-tag-zeta"]
        self.assertTrue(all(r["local_load_state"] == "preloaded_warm" for r in zeta_runs))
        alpha_runs = [r for r in report["runs"] if r.get("upstream_model") == "synth-tag-alpha"]
        self.assertTrue(all(r["local_load_state"] == "cold_load" for r in alpha_runs))


if __name__ == "__main__":
    unittest.main()
