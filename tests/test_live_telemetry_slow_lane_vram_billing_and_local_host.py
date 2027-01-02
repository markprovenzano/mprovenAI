"""Synthetic regression tests for telemetry slow-lane, VRAM, billing, and local-host fixes."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from adapters.budget import CycleBudgetConfig, CycleBudgetTracker
from adapters.cli import _LIVE_UNLOCK_VERBS, build_unified_cli_parser, run_unified_cli
from adapters.contract_parts.lineage import canonical_provider_key
from adapters.contracts import ModelInvocationRequest
from adapters.eval_parts.canaries.skill_lift import compute_panel_provider_diversity
from adapters.eval_parts.execution.modality import (
    LIFECYCLE_DEFERRED_MODALITY,
    classify_model_lifecycle_state,
    classify_model_modality,
)
from adapters.eval_parts.execution.runtime_policy import (
    EvalRuntimePolicy,
    load_eval_runtime_policy,
)
from adapters.eval_parts.execution.slow_lane import (
    SlowLaneGate,
    effective_job_timeout_seconds,
    record_slot_timeout_cooldown,
)
from adapters.eval_parts.faults.runtime_exclusions import active_runtime_exclusion_keys
from adapters.eval_parts.scheduling.explore_state import sync_degraded_cooldowns_from_runs
from adapters.eval_parts.scheduling.local_schedule import group_local_jobs_by_model
from adapters.eval_parts.scheduling.targeting import format_targeting_and_vram_lines
from adapters.eval_parts.scoring.metrics import extract_run_metric
from adapters.model_check_parts.fault_attribution import (
    FAULT_SKIPPED_BY_MODALITY,
    classify_from_probes,
    is_non_chat_endpoint_error,
)
from adapters.model_check_parts.reviewer_routing import select_cross_provider_reviewers
from adapters.onboarding_parts.local_roster_hygiene import inspect_local_ollama_roster_hygiene
from adapters.onboarding_parts.local_roster_stats import (
    load_warehouse_local_stats,
    lookup_tag_stats,
)
from adapters.onboarding_parts.local_vram import resolve_live_local_load_state
from adapters.pipeline_parts.task_graph_routing import route_task_graph_wave
from adapters.quota_parts.admission import TelemetryAdmissionController
from adapters.quota_parts.compute_cloud_bench import build_provider_model_bench
from adapters.quota_parts.compute_cloud_rank import select_distinct_feedback_checker
from adapters.quota_parts.compute_cloud_signals import lookup_warehouse_signal, warehouse_signals
from adapters.quota_parts.governor import QuotaGovernor
from adapters.quota_parts.integration import execute_governed_http
from adapters.quota_parts.policy import AimdPolicy
from adapters.quota_parts.slot_faults import pressure_scope
from adapters.transport_parts.constants import HttpTransportResponse
from adapters.transport_parts.status import classify_http_status_error

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.gates import negative_framing_detector
from mprovenAI.harness.runtime_policy import select_next_roadmap_slice


class _SynthClock:
    def __init__(self, now: float = 1_900_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _slot(slot_id: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "model_id": slot_id,
        "provider": "synth-prov-alpha",
        "adapter_type": "openai_compatible",
        "endpoint_url": "https://synth-alpha.invalid/v1",
        "upstream_model": "synth-org/synth-alpha-7b",
        "secret_ref": "secret://local_env/workspace/synth_key_a",
        "privacy_tier": "cloud_zero_retention",
        "latency_p95_ms": 600,
        "timeout_seconds": 45,
        "rpm_limit": 30,
        "tpm_limit": 100000,
        "status": "active",
        "quota_pool_key": f"synth-pool-{slot_id}",
    }
    base.update(overrides)
    return base


class TestLiveTelemetrySlowLaneVramBillingAndLocalHost(unittest.TestCase):
    """Regression coverage for all seven surgical live runtime, telemetry, and routing fixes."""

    def test_fix1_telemetry_slow_lane_timeout_headroom_and_bounded_cooldown(self) -> None:
        live_pol = load_eval_runtime_policy()
        self.assertEqual(live_pol.slot_timeout_cooldown_seconds, 10.0)
        stale_slot = _slot("synth-slot-stale", latency_p95_ms=500, timeout_seconds=45)
        catalog = {"models": [stale_slot]}
        pol = EvalRuntimePolicy(
            slow_lane_latency_p95_ms=2500,
            slow_lane_timeout_seconds=90.0,
            slot_timeout_cooldown_seconds=10.0,
        )
        admission = TelemetryAdmissionController()
        admission.rolling.record(
            "synth-slot-stale", latency_ms=14500, timed_out=False, failed=False
        )
        gate_fb = SlowLaneGate(
            catalog, observed_latencies={"synth-slot-stale": 14000.0}, runtime_policy=pol
        )
        gate_roll = SlowLaneGate(catalog, admission=admission, runtime_policy=pol)
        self.assertTrue(gate_fb.is_slow_slot("synth-slot-stale"))
        self.assertTrue(gate_roll.is_slow_slot("synth-slot-stale"))
        ctx = {
            "models_catalog": catalog,
            "eval_runtime_policy": pol,
            "routing_feedback": {
                "slot_outcomes": {"synth-slot-stale": {"median_latency_ms": 15000}}
            },
        }
        tracker = CycleBudgetTracker(
            CycleBudgetConfig(policy_id="synth", max_latency_ms=120000, max_wall_clock_seconds=600)
        )
        self.assertEqual(
            effective_job_timeout_seconds(ctx, tracker, slot_id="synth-slot-stale"), 90.0
        )
        tight = CycleBudgetTracker(
            CycleBudgetConfig(policy_id="synth", max_latency_ms=120000, max_wall_clock_seconds=40)
        )
        clamped = effective_job_timeout_seconds(ctx, tight, slot_id="synth-slot-stale")
        assert clamped is not None
        self.assertLessEqual(clamped, 40.0)
        clock = _SynthClock()
        aimd = AimdPolicy(1, 0.5, 1, 4, 30, ("retry-after", "x-ratelimit-*"))
        with tempfile.TemporaryDirectory() as tmp:
            gov = QuotaGovernor(aimd, state_path=Path(tmp) / "q.json", clock=clock)
            gov_ctx: dict[str, Any] = {**ctx, "quota_governor": gov}
            first_backoff = record_slot_timeout_cooldown("synth-slot-stale", None, gov_ctx)
            self.assertEqual(first_backoff, 0.0)
            self.assertEqual(gov.status()["slot_cooldowns"], [])
            second_backoff = record_slot_timeout_cooldown("synth-slot-stale", None, gov_ctx)
            self.assertGreater(second_backoff, 0.0)
            rem = gov.status()["slot_cooldowns"][0]["cooldown_seconds"]
            self.assertGreater(rem, 0.0)
            self.assertLessEqual(rem, 60.0)
        nim_doc, err = load_catalog_payload(
            Path("catalogs/models/04_nvidia_nim_candidate_slots.json")
        )
        self.assertIsNone(err)
        assert isinstance(nim_doc, dict)
        for entry in nim_doc["models"]:
            if entry.get("status") == "planned":
                self.assertGreaterEqual(int(entry["latency_p95_ms"]), 3500)
                self.assertGreaterEqual(int(entry["timeout_seconds"]), 90)

    def test_fix2_cloud_drafter_never_leaks_into_local_vram_telemetry(self) -> None:
        local_slots = {"synth-local-slot"}
        jobs = [
            {
                "pass_index": 1,
                "tested_role": "drafter",
                "slot_id": "synth-cloud-drafter",
                "checker_slot_id": "synth-local-slot",
                "case": {"case_id": "synth_case_1"},
            },
            {
                "pass_index": 1,
                "tested_role": "drafter",
                "slot_id": "synth-local-slot",
                "checker_slot_id": "synth-cloud-drafter",
                "case": {"case_id": "synth_case_2"},
            },
        ]
        cloud_jobs, local_jobs = group_local_jobs_by_model(
            jobs,
            local_slots=local_slots,
            resolved_local={"synth-local-slot": "synth-local-tag:7b"},
            preloaded_models=set(),
        )
        self.assertEqual(cloud_jobs, [])
        self.assertEqual(len(local_jobs), 2)
        by_sid = {j["slot_id"]: j for j in local_jobs}
        self.assertIsNone(by_sid["synth-cloud-drafter"]["local_load_state"])
        self.assertFalse(by_sid["synth-cloud-drafter"]["local_cold_load"])
        self.assertIn(
            by_sid["synth-local-slot"]["local_load_state"], {"cold_load", "preloaded_warm"}
        )
        stale_cloud = dict(
            by_sid["synth-cloud-drafter"], local_load_state="cold_load", local_cold_load=True
        )
        resolve_live_local_load_state(
            stale_cloud, "synth-cloud-drafter", None, {"local_slot_set": local_slots}
        )
        self.assertIsNone(stale_cloud["local_load_state"])
        self.assertFalse(stale_cloud["local_cold_load"])
        metric = extract_run_metric(
            dict(by_sid["synth-cloud-drafter"], local_load_state="cold_load", local_cold_load=True),
            {
                "status": "ok",
                "agreement_status": "agreed",
                "drafter": {"status": "ok", "latency_ms": 900},
            },
            local_slots=local_slots,
        )
        self.assertIsNone(metric["local_load_state"])
        self.assertFalse(metric["local_cold_load"])
        lines = format_targeting_and_vram_lines(
            {},
            {
                "synth-cloud-drafter": {"warm_runs": 0, "cold_load_runs": 0},
                "synth-local-slot": {"warm_runs": 2, "warm_p50_ms": 500.0, "cold_load_runs": 0},
            },
        )
        joined = "\n".join(lines)
        self.assertIn("synth-local-slot", joined)
        self.assertNotIn("synth-cloud-drafter", joined)

    def test_fix3_canonical_local_provider_unification_and_latest_roster_lookup(self) -> None:
        for prov in ("local_gpu", "ollama", "local", "local_cpu", "vllm", "llama_cpp", "lm_studio"):
            self.assertEqual(canonical_provider_key(prov), "local_gpu")
        self.assertEqual(
            canonical_provider_key("vllm", endpoint_url="https://synth-vllm.invalid/v1"), "vllm"
        )
        self.assertEqual(
            canonical_provider_key("vllm", endpoint_url="http://127.0.0.1:8000/v1"), "local_gpu"
        )
        self.assertEqual(canonical_provider_key("synth_cloud_a"), "synth_cloud_a")
        local_a = _slot(
            "synth-local-a",
            provider="local_gpu",
            endpoint_url="http://localhost:11434/v1",
            upstream_model="synth-alpha:14b",
            secret_ref=None,
            privacy_tier="local_only",
        )
        local_b = _slot(
            "synth-local-b",
            provider="ollama",
            endpoint_url="http://127.0.0.1:11434/v1",
            upstream_model="synth-beta-1.5",
            secret_ref=None,
            privacy_tier="local_only",
        )
        cloud_c = _slot(
            "synth-cloud-c",
            provider="synth_cloud_c",
            endpoint_url="https://synth-c.invalid/v1",
            upstream_model="synth-org/synth-gamma-70b",
        )
        catalog = {"models": [local_a, local_b, cloud_c]}
        div = compute_panel_provider_diversity(
            ["synth-local-a", "synth-local-b", "synth-cloud-c"], catalog, stakes="high"
        )
        self.assertEqual(div["providers"], ["local_gpu", "synth_cloud_c"])
        self.assertEqual(div["distinct_providers"], 2)
        revs = select_cross_provider_reviewers(
            drafter_slot_id="synth-local-a",
            models_catalog=catalog,
            ready_slot_ids=["synth-local-a", "synth-local-b", "synth-cloud-c"],
            count=1,
        )
        self.assertEqual(revs[0]["slot_id"], "synth-cloud-c")
        checker = select_distinct_feedback_checker(
            "synth-local-a",
            ["synth-local-a", "synth-local-b", "synth-cloud-c"],
            {"synth-local-a": local_a, "synth-local-b": local_b, "synth-cloud-c": cloud_c},
        )
        self.assertEqual(checker, "synth-cloud-c")
        wave = route_task_graph_wave(
            [{"node_id": "n1"}, {"node_id": "n2"}],
            models_catalog=catalog,
            ready_slot_ids=["synth-local-a", "synth-local-b", "synth-cloud-c"],
            admission=TelemetryAdmissionController(),
        )
        self.assertEqual(len({row["provider"] for row in wave}), 2)
        self.assertNotIn("ollama", {row["provider"] for row in wave})
        bench = build_provider_model_bench(
            models_catalog=catalog,
            feedback={"slot_outcomes": {}},
            quota_state={"pools": []},
            provider_cache_path=Path("ledger/absent_synth_cache.json"),
            warehouse_path=Path("ledger/absent_synth_wh.sqlite"),
            ready_local_slots=["synth-local-a", "synth-local-b"],
            ready_cloud_slots=["synth-cloud-c"],
        )
        self.assertEqual(sorted(bench["providers"]), ["local_gpu", "synth_cloud_c"])
        self.assertEqual(bench["ready_pools"], ["local_gpu", "synth_cloud_c"])
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "wh.sqlite"
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE VIEW v_model_behavior_dossier AS "
                "SELECT 'synth-local-b' AS slot_id, 'ollama' AS provider, "
                "'synth-beta-1.5' AS upstream_model, 26 AS trial_count, "
                "0.9231 AS pass_rate, 1850.0 AS p50_latency_ms, 1720.0 AS warm_p50_ms"
            )
            conn.commit()
            conn.close()
            wh_stats = load_warehouse_local_stats(db)
            matched = lookup_tag_stats(
                "synth-beta-1.5:latest", wh_stats, {}, slot_ids=["synth-local-b"]
            )
            self.assertEqual(matched["samples"], 26)
            self.assertAlmostEqual(matched["pass_rate"], 0.9231, places=4)
            hygiene = inspect_local_ollama_roster_hygiene(
                Path(tmp),
                models_catalog=catalog,
                onboarding_profiles={"profiles": []},
                local_discovery={
                    "any_reachable": True,
                    "discovered_models": ["synth-beta-1.5:latest"],
                    "resolved_local_models": {"synth-local-b": "synth-beta-1.5:latest"},
                },
                analytics_db_path=db,
            )
            self.assertEqual(hygiene["tags"][0]["samples"], 26)
            self.assertEqual(hygiene["tags"][0]["warm_p50_ms"], 1720.0)

    def test_fix4_warehouse_multi_row_indexing_prevents_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "wh.sqlite"
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE dossier_src (slot_id TEXT, upstream_model TEXT, "
                "pass_rate REAL, p50_latency_ms REAL, trial_count INTEGER)"
            )
            conn.executemany(
                "INSERT INTO dossier_src VALUES (?, ?, ?, ?, ?)",
                [
                    ("synth-local-a", "synth-primary:27b", 0.96, 2100.0, 24),
                    ("synth-local-a", "synth-tiny:7b", 1.0, 700.0, 3),
                ],
            )
            conn.execute("CREATE VIEW v_model_behavior_dossier AS SELECT * FROM dossier_src")
            conn.execute(
                "CREATE TABLE dim_models (model_sk INTEGER, slot_id TEXT, "
                "upstream_model TEXT, is_current INTEGER)"
            )
            conn.execute(
                "CREATE TABLE fact_trials (model_sk INTEGER, output_tokens INTEGER, passed INTEGER)"
            )
            conn.executemany(
                "INSERT INTO dim_models VALUES (?, ?, ?, 1)",
                [(1, "synth-local-a", "synth-primary:27b"), (2, "synth-local-a", "synth-tiny:7b")],
            )
            conn.executemany("INSERT INTO fact_trials VALUES (?, ?, 1)", [(1, 220), (2, 80)])
            conn.commit()
            conn.close()
            wh = warehouse_signals(db)
            self.assertEqual(wh["synth-local-a"]["capability_runs"], 24)
            tiny = lookup_warehouse_signal(wh, "synth-local-a", "synth-tiny:7b")
            self.assertEqual(tiny["capability_runs"], 3)
            self.assertEqual(tiny["avg_output_tokens"], 80.0)
            local_slot = _slot(
                "synth-local-a",
                provider="local_gpu",
                endpoint_url="http://localhost:11434/v1",
                upstream_model="synth-primary:27b",
                secret_ref=None,
                privacy_tier="local_only",
            )
            bench = build_provider_model_bench(
                models_catalog={"models": [local_slot]},
                feedback={"slot_outcomes": {}},
                quota_state={"pools": []},
                provider_cache_path=Path("ledger/absent_synth_cache.json"),
                warehouse_path=db,
                ready_local_slots=["synth-local-a"],
                resolved_local_models={"synth-local-a": "synth-primary:27b"},
            )
            self.assertEqual(bench["providers"]["local_gpu"][0]["capability_runs"], 24)
            self.assertAlmostEqual(bench["providers"]["local_gpu"][0]["pass_rate"], 0.96, places=2)

    def test_fix5_http_429_billing_exhaustion_is_variant_scoped_not_pool_429(self) -> None:
        body = (
            '{"error":{"message":"Insufficient balance or no resource package. Please recharge."}}'
        )
        err = classify_http_status_error(429, model_id="synth-slot-shared", safe_detail=body)
        self.assertEqual(err.failure_id, "billing_required")
        self.assertFalse(err.retryable)
        self.assertEqual(negative_framing_detector(err.plain_english_guidance), [])
        self.assertIsNone(pressure_scope(429, "billing_required", detail=body))
        self.assertIsNone(pressure_scope(429, "model_unavailable", detail=body))
        clock = _SynthClock()
        aimd = AimdPolicy(1, 0.5, 1, 4, 30, ("retry-after", "x-ratelimit-*"))
        shared_slot = _slot(
            "synth-slot-shared",
            provider="synth_prov_shared",
            upstream_model="synth-free-base",
            quota_pool_key="synth_prov_shared:account",
        )
        with tempfile.TemporaryDirectory() as tmp:
            gov = QuotaGovernor(aimd, state_path=Path(tmp) / "q.json", clock=clock)
            req = ModelInvocationRequest(
                model_id="synth-slot-shared",
                provider="synth_prov_shared",
                adapter_type="openai_compatible",
                projected_slice={},
                projected_prompt="hi",
                endpoint_url="https://synth-alpha.invalid/v1",
                upstream_model="synth-paid-variant",
                secret_ref="secret://local_env/workspace/synth_key_a",
                quota_pool_key="synth_prov_shared:account",
            )
            execute_governed_http(
                req,
                lambda: HttpTransportResponse(
                    status_code=429, body=body, headers={}, latency_ms=120
                ),
                governor=gov,
            )
            ctrl = TelemetryAdmissionController(governor=gov, clock=clock)
            scope = ctrl.record_outcome(
                shared_slot,
                upstream_model="synth-paid-variant",
                succeeded=False,
                status_code=429,
                failure_reason="billing_required",
                error_detail=body,
                billing_required=True,
            )
            self.assertEqual(scope, "variant")
            self.assertFalse(ctrl.admit(shared_slot, upstream_model="synth-paid-variant").admitted)
            base_dec = ctrl.admit(shared_slot, upstream_model="synth-free-base")
            self.assertTrue(base_dec.admitted)
            self.assertEqual(base_dec.remaining_seconds, 0.0)
        var_metric = extract_run_metric(
            {
                "pass_index": 1,
                "tested_role": "drafter",
                "slot_id": "synth-slot-shared",
                "display_slot_id": "synth-slot-shared[synth-paid-variant]",
                "upstream_model_override": "synth-paid-variant",
                "is_exploration_variant": True,
                "checker_slot_id": "synth-checker",
                "case": {"case_id": "synth_case"},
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
        self.assertTrue(var_metric["billing_required"])
        self.assertFalse(var_metric["rate_limited"])
        self.assertIsNone(var_metric["reward_signal"])

    def test_fix6_audio_turn_detection_deferred_in_modality_holding_pen(self) -> None:
        self.assertEqual(classify_model_modality("synth-org/synth-smart-turn-v2"), "audio_stt")
        self.assertEqual(classify_model_modality("synth-org/synth-turn-detect-v1"), "audio_stt")
        life = classify_model_lifecycle_state("synth-org/synth-smart-turn-v2")
        self.assertEqual(life["lifecycle_state"], LIFECYCLE_DEFERRED_MODALITY)
        self.assertEqual(life["required_harness"], "audio_stt_eval")
        audio_err = (
            "required properties at '/audio' are 'body,contentType', "
            "required properties at '/' are 'audio'"
        )
        self.assertTrue(is_non_chat_endpoint_error(audio_err))
        fc, fid, _guidance = classify_from_probes(
            400, audio_err, {"passed": False, "status_code": 400, "detail": audio_err}, None
        )
        self.assertEqual((fc, fid), (FAULT_SKIPPED_BY_MODALITY, "skipped_by_modality"))
        metric = extract_run_metric(
            {
                "pass_index": 1,
                "tested_role": "drafter",
                "slot_id": "synth-cf-slot",
                "upstream_model_override": "synth-org/synth-smart-turn-v2",
                "checker_slot_id": "synth-checker",
                "case": {"case_id": "synth_case"},
            },
            {
                "status": "error",
                "agreement_status": "blocked",
                "drafter": {
                    "status": "error",
                    "error": {
                        "status_code": 400,
                        "fault_class": "INTERNAL_ADAPTER",
                        "detail": audio_err,
                    },
                },
            },
        )
        self.assertEqual(metric["fault_class"], "SKIPPED_BY_MODALITY")
        self.assertEqual(metric["failure_reason"], "skipped_by_modality")
        self.assertIsNone(metric["reward_signal"])
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "explore_state.json"
            recs = sync_degraded_cooldowns_from_runs(
                [metric],
                models_catalog={"models": [_slot("synth-cf-slot", provider="synth_cf")]},
                explore_state_path=state_path,
            )
            self.assertEqual(recs[0]["fault_class"], "SKIPPED_BY_MODALITY")
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(
                ("synth_cf", "synth-org/synth-smart-turn-v2"), active_runtime_exclusion_keys(saved)
            )

    def test_fix7_maintain_secret_backend_cli_parity_and_roadmap_backfill(self) -> None:
        self.assertIn("maintain", _LIVE_UNLOCK_VERBS)
        args = build_unified_cli_parser().parse_args(
            ["maintain", "--secret-backend", "synth_vault", "--no-prompt", "--json"]
        )
        self.assertEqual(args.secret_backend, "synth_vault")
        self.assertTrue(args.no_prompt)
        captured: list[Any] = []

        def _fake_maintain(req: Any) -> dict[str, Any]:
            captured.append(req)
            return {"status": "dry_run", "catalogs_mutated": False, "proposals": []}

        with (
            mock.patch("adapters.cli.maintain_model_slots", side_effect=_fake_maintain),
            mock.patch("adapters.cli._offer_live_unlock"),
            mock.patch("builtins.print"),
        ):
            rc = run_unified_cli(
                ["maintain", "--secret-backend", "synth_vault", "--no-prompt", "--json"]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(captured[0].preferred_secret_backend, "synth_vault")
        completed, err = load_catalog_payload(
            Path("catalogs/roadmap_completed/06_real_work_evals.json")
        )
        self.assertIsNone(err)
        assert isinstance(completed, dict)
        pr168 = next(
            row
            for row in completed["completed_slices"]
            if row["slice_id"] == "orch-bounded-task-graph-worktrees"
        )
        self.assertEqual(pr168["merged_commit"], "5419e08")
        self.assertTrue(
            any(
                row["slice_id"] == "oss-pattern-scout-and-adapter-adoption"
                for row in completed["completed_slices"]
            )
        )
        ranked = select_next_roadmap_slice(Path("."))
        self.assertEqual(ranked["status"], "selected")
        self.assertNotEqual(ranked["selected_slice"]["status"], "deferred")
        roadmap, r_err = load_catalog_payload(Path("catalogs/roadmap.json"))
        self.assertIsNone(r_err)
        assert isinstance(roadmap, dict)
        ui_slice = next(
            row for row in roadmap["slices"] if row["slice_id"] == "thin-local-ui-and-edge-bridge"
        )
        self.assertEqual(ui_slice["status"], "deferred")
        self.assertEqual(len(ui_slice["activation_triggers"]), 3)


if __name__ == "__main__":
    unittest.main()
