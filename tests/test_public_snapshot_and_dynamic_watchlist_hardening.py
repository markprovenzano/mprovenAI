"""Synthetic unit tests for PR #153 across all 5 workstreams."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any

from adapters.cli import build_unified_cli_parser, doctor_argv
from adapters.contracts import EnvSecretResolver, build_model_request_from_catalog
from adapters.eval_parts.canaries.canary_cases import build_reviewer_canary_cases
from adapters.eval_parts.canaries.canary_eval import (
    grade_reviewer_canary_response,
    summarize_skill_lift_telemetry,
)
from adapters.eval_parts.canaries.skill_lift import classify_pair_flip
from adapters.eval_parts.execution.job_guards import sync_degraded_cooldowns_from_runs
from adapters.eval_parts.execution.modality import (
    classify_model_modality,
    collect_deferred_modality_models,
)
from adapters.eval_parts.execution.runner import run_eval_sweep
from adapters.eval_parts.execution.runtime_policy import load_eval_runtime_policy
from adapters.eval_parts.scheduling.cases import (
    build_role_and_skill_cases,
    collect_dimension_buckets,
    interleave_dimension_buckets,
)
from adapters.eval_parts.scheduling.coverage import CellCoverage, CoverageSnapshot
from adapters.eval_parts.scheduling.exploration import plan_exploration_rotation
from adapters.eval_parts.scheduling.exploration_pools import build_provider_pools
from adapters.eval_parts.scheduling.explore_state import load_explore_state
from adapters.eval_parts.scoring.digest import summarize_sweep_results
from adapters.eval_parts.scoring.metrics import extract_run_metric
from adapters.eval_parts.scoring.pareto import pareto_frontier
from adapters.eval_parts.scoring.public_snapshot import (
    PUBLIC_SNAPSHOT_SCHEMA_PATH,
    build_public_snapshot,
    export_public_snapshot,
    find_public_snapshot_sanitization_violations,
)
from adapters.eval_parts.scoring.scoreboard import derive_actionable_recommendations
from adapters.model_check_parts.fault_attribution import attribute_http_fault
from adapters.onboarding_parts.discovery import run_runtime_doctor
from adapters.onboarding_parts.model_watchlist import (
    LIFECYCLE_CANDIDATE,
    load_model_watchlist,
    load_outage_watchlist_policy,
    record_watchlist_outage,
    save_model_watchlist,
)
from adapters.onboarding_parts.provider_discovery import discover_cloud_provider_models
from adapters.onboarding_parts.watchlist_probe import sync_watchlist_from_runs
from adapters.transport import GenericCatalogModelAdapter
from adapters.transport_parts.constants import HttpTransportResponse

from mprovenAI.harness.runtime_policy import select_next_roadmap_slice
from mprovenAI.harness.validate import load_schema, validate_payload


def _synth_cloud_models() -> dict[str, Any]:
    return {
        "models": [
            {
                "model_id": "synth_slot_open",
                "provider": "synth_open",
                "adapter_type": "openai_compatible",
                "endpoint_url": "https://open.synth.invalid/v1",
                "upstream_model": "synth/open-chat-v1",
                "secret_ref": "secret://local_env/synth/open_key",
                "auth_header": "Authorization",
                "auth_scheme": "Bearer",
                "api_path": "/chat/completions",
                "timeout_seconds": 30,
                "status": "active",
            },
            {
                "model_id": "synth_slot_cool",
                "provider": "synth_cool",
                "adapter_type": "openai_compatible",
                "endpoint_url": "https://cool.synth.invalid/v1",
                "upstream_model": "synth/cool-chat-v1",
                "secret_ref": "secret://local_env/synth/cool_key",
                "auth_header": "Authorization",
                "auth_scheme": "Bearer",
                "api_path": "/chat/completions",
                "timeout_seconds": 30,
                "status": "active",
            },
        ]
    }


class TestWorkstream1DynamicDimensionPriority(unittest.TestCase):
    """Workstream 1: dynamic empirical coverage-deficit ordering with zero static priority."""

    def test_less_sampled_dimensions_order_ahead_of_tools(self) -> None:
        cov = CoverageSnapshot(
            source="test",
            has_history=True,
            tool_counts={"synth_t1": 5, "synth_t2": 4},
            role_counts={"synth_r1": 3, "synth_r2": 2},
            skill_counts={"synth-s1": 0, "synth-s2": 1},
            input_format_counts={"synth_in1": 0, "synth_in2": 0},
            output_format_counts={"synth_out1": 1, "synth_out2": 2},
            dimension_stats={
                ("tools", "synth_t1"): CellCoverage(samples=5, passed=5),
                ("tools", "synth_t2"): CellCoverage(samples=4, passed=4),
            },
        )
        kw: dict[str, Any] = {
            "include_roles": True,
            "include_skills": True,
            "include_formats": True,
            "roles_catalog": {"roles": [{"role_id": "synth_r1"}, {"role_id": "synth_r2"}]},
            "skills_catalog": {
                "skills": [
                    {"skill_id": "synth-s1", "is_core": False, "status": "active"},
                    {"skill_id": "synth-s2", "is_core": False, "status": "active"},
                ]
            },
            "tools_catalog": {"tools": [{"tool_id": "synth_t1"}, {"tool_id": "synth_t2"}]},
            "input_formats_catalog": {
                "input_formats": [{"format_id": "synth_in1"}, {"format_id": "synth_in2"}]
            },
            "output_formats_catalog": {
                "output_formats": [{"format_id": "synth_out1"}, {"format_id": "synth_out2"}]
            },
            "coverage": cov,
            "targeting_mode": "coverage",
        }
        buckets = collect_dimension_buckets(
            **kw,
            roles_catalog_path=Path("catalogs/roles.json"),
            skills_catalog_path=Path("catalogs/skills.json"),
            load_mapping_fn=lambda supplied, _p: supplied,
        )
        bucket_kinds = [b[0]["kind"] for b in buckets]
        # input_formats has 100% zero-sample share -> first; skills has 50% zero-sample -> second;
        # output_formats min=1 -> third; roles min=2 -> fourth; tools min=4 -> last!
        self.assertEqual(bucket_kinds, ["input_format", "skill", "output_format", "role", "tool"])

        selected = build_role_and_skill_cases(max_cases=3, **kw)
        selected_kinds = [c["kind"] for c in selected]
        self.assertEqual(selected_kinds, ["input_format", "skill", "output_format", "role", "tool"])

        # Direct interleave_dimension_buckets with reversed input still sorts dynamically
        direct = interleave_dimension_buckets(
            list(reversed(buckets)), max_cases=3, coverage=cov, targeting_mode="coverage"
        )
        self.assertEqual(
            [c["kind"] for c in direct], ["input_format", "skill", "output_format", "role", "tool"]
        )


class TestWorkstream2WatchlistAggregationAndAutoProbing(unittest.TestCase):
    """Workstream 2: per-model outage aggregation, automatic sweep probing, and doctor flag."""

    def test_mixed_ok_and_timeout_runs_do_not_watchlist_and_graduate_existing(self) -> None:
        models_cat = _synth_cloud_models()
        policy = load_outage_watchlist_policy()
        self.assertGreaterEqual(policy.watchlist_max_probes_per_sweep, 1)

        with tempfile.TemporaryDirectory() as tmp:
            wl_path = Path(tmp) / "model_watchlist.json"
            state = load_model_watchlist(wl_path)
            record_watchlist_outage(
                state,
                provider="synth_open",
                upstream_model="synth/open-chat-v1",
                slot_id="synth_slot_open",
                status_code=503,
                now=1000.0,
                policy=policy,
            )
            save_model_watchlist(wl_path, state)

            runs: list[dict[str, Any]] = [
                {
                    "base_slot_id": "synth_slot_open",
                    "upstream_model": "synth/open-chat-v1",
                    "status": "blocked",
                    "job_timed_out": True,
                    "failure_reason": "provider_timeout",
                },
                {
                    "base_slot_id": "synth_slot_open",
                    "upstream_model": "synth/open-chat-v1",
                    "status": "ok",
                },
                {
                    "base_slot_id": "synth_slot_cool",
                    "upstream_model": "synth/cool-chat-v1",
                    "status": "blocked",
                    "last_http_status": 503,
                    "failure_reason": "model_unavailable",
                    "fault_class": "UPSTREAM_PROVIDER_FAULT",
                },
                {
                    "base_slot_id": "synth_slot_cool",
                    "upstream_model": "synth/cool-chat-v1",
                    "status": "blocked",
                    "job_timed_out": True,
                    "failure_reason": "provider_timeout",
                },
            ]
            synced = sync_watchlist_from_runs(
                runs, models_catalog=models_cat, watchlist_path=wl_path, now=2000.0, policy=policy
            )
            self.assertEqual(len(synced["graduated"]), 1)
            self.assertEqual(synced["graduated"][0]["upstream_model"], "synth/open-chat-v1")
            self.assertEqual(len(synced["recorded"]), 1)
            self.assertEqual(synced["recorded"][0]["upstream_model"], "synth/cool-chat-v1")
            self.assertEqual(synced["recorded"][0]["consecutive_outage_probes"], 1)

            reloaded = load_model_watchlist(wl_path)
            self.assertNotIn("synth_open|synth/open-chat-v1", reloaded["entries"])
            self.assertIn("synth_cool|synth/cool-chat-v1", reloaded["entries"])

    def test_eval_sweep_auto_probes_due_watchlist_skipping_cooling_pool(self) -> None:
        models_cat = _synth_cloud_models()
        resolver = EnvSecretResolver(env_getter=lambda _k: "synth-secret-token")

        with tempfile.TemporaryDirectory() as tmp:
            wl_path = Path(tmp) / "model_watchlist.json"
            state = load_model_watchlist(wl_path)
            record_watchlist_outage(
                state,
                provider="synth_open",
                upstream_model="synth/due-recovered-v1",
                slot_id="synth_slot_open",
                status_code=503,
                now=1.0,
            )
            record_watchlist_outage(
                state,
                provider="synth_cool",
                upstream_model="synth/due-cooling-v1",
                slot_id="synth_slot_cool",
                status_code=503,
                now=1.0,
            )
            for e in state["entries"].values():
                e["next_probe_epoch"] = 10.0
            save_model_watchlist(wl_path, state)

            probed_models: list[str] = []

            def fake_http(_url: str, _hdrs: Any, body: bytes, _t: int) -> HttpTransportResponse:
                model = str(json.loads(body.decode("utf-8"))["model"])
                probed_models.append(model)
                return HttpTransportResponse(status_code=200, headers={}, body='{"choices":[]}')

            def fake_doctor(*_a: Any, **_kw: Any) -> dict[str, Any]:
                return {
                    "ready_local_slots": [],
                    "ready_cloud_slots": ["synth_slot_open"],
                    "paused_slots": [],
                    "slot_diagnostics": [
                        {
                            "model_id": "synth_slot_open",
                            "health_status": "healthy",
                            "upstream_model": "synth/open-chat-v1",
                        }
                    ],
                }

            def fake_loop(*_a: Any, **_kw: Any) -> dict[str, Any]:
                return {
                    "status": "ok",
                    "agreement_status": "agreed",
                    "drafter": {
                        "status": "ok",
                        "latency_ms": 250,
                        "input_tokens": 20,
                        "output_tokens": 20,
                        "upstream_model": "synth/open-chat-v1",
                    },
                    "mismatch_checker": {
                        "status": "ok",
                        "parsed_json": {
                            "verdict": "approved",
                            "mismatches": [],
                            "unverified_claims": [],
                            "scope_violations": [],
                            "blocking_gate_ids": [],
                            "confidence": 0.95,
                            "plain_english_summary": "Verified clean response.",
                        },
                    },
                    "gates": {"passed": True},
                    "metrics": {"total_latency_ms": 250},
                    "rl_trajectory_record": {"reward_signal": 1.0},
                }

            far_future = 9_999_999_999.0
            quota_state = {
                "pools": {"pool|synth_cool|cool.synth.invalid|any": {"cooldown_until": far_future}}
            }
            report = run_eval_sweep(
                scope="cloud",
                passes=1,
                max_cases=1,
                models_catalog=models_cat,
                secrets_catalog={"adapters": [{"id": "local_env", "status": "active"}]},
                doctor_runner=fake_doctor,
                gate_loop_runner=fake_loop,
                secret_resolver=resolver,
                http_transport=fake_http,
                quota_state=quota_state,
                watchlist_path=wl_path,
            )
            self.assertFalse(report["catalogs_mutated"])
            self.assertEqual(probed_models, ["synth/due-recovered-v1"])
            wp = report["watchlist_probes"]
            self.assertEqual(wp["probed_count"], 1)
            self.assertEqual(wp["graduated"][0]["lifecycle_state"], LIFECYCLE_CANDIDATE)
            self.assertEqual(wp["skipped"][0]["reason"], "provider_pool_cooling")
            self.assertIn("watchlist_probes", report["summary"])

    def test_doctor_probe_watchlist_opt_in_only(self) -> None:
        args = build_unified_cli_parser().parse_args(["doctor", "--probe-watchlist"])
        self.assertIn("--probe-watchlist", doctor_argv(args))
        models_cat = _synth_cloud_models()
        resolver = EnvSecretResolver(env_getter=lambda _k: "synth-secret-token")

        with tempfile.TemporaryDirectory() as tmp:
            wl_path = Path(tmp) / "model_watchlist.json"
            state = load_model_watchlist(wl_path)
            record_watchlist_outage(
                state,
                provider="synth_open",
                upstream_model="synth/due-doc-v1",
                slot_id="synth_slot_open",
                status_code=503,
                now=1.0,
            )
            state["entries"]["synth_open|synth/due-doc-v1"]["next_probe_epoch"] = 10.0
            save_model_watchlist(wl_path, state)

            calls: list[str] = []

            def fake_http(_url: str, _hdrs: Any, body: bytes, _t: int) -> HttpTransportResponse:
                calls.append(str(json.loads(body.decode("utf-8"))["model"]))
                return HttpTransportResponse(status_code=200, headers={}, body='{"choices":[]}')

            # Default doctor stays strictly read-only
            doc_ro = run_runtime_doctor(
                models_cat,
                secrets_catalog={"adapters": [{"id": "local_env", "status": "active"}]},
                secret_resolver=resolver,
                watchlist_path=wl_path,
                discover_cloud_models=False,
                http_transport=fake_http,
                clock=lambda: 500.0,
            )
            self.assertEqual(calls, [])
            self.assertNotIn("watchlist_probes", doc_ro)
            self.assertEqual(doc_ro["model_watchlist"]["count"], 1)

            # Opt-in probe_watchlist probes and graduates recovery
            doc_probe = run_runtime_doctor(
                models_cat,
                secrets_catalog={"adapters": [{"id": "local_env", "status": "active"}]},
                secret_resolver=resolver,
                watchlist_path=wl_path,
                discover_cloud_models=False,
                probe_watchlist=True,
                http_transport=fake_http,
                clock=lambda: 500.0,
            )
            self.assertEqual(calls, ["synth/due-doc-v1"])
            self.assertFalse(doc_probe["catalogs_mutated"])
            self.assertEqual(doc_probe["watchlist_probes"]["probed_count"], 1)
            self.assertEqual(doc_probe["model_watchlist"]["count"], 0)


class TestWorkstream3ModalityExclusionsAndParetoGuardrails(unittest.TestCase):
    """Workstream 3: metadata-first modality, zero-penalty exclusions, and Pareto guardrails."""

    def test_metadata_first_modality_detection_and_cache_persistence(self) -> None:
        self.assertEqual(
            classify_model_modality(
                "synth/brand-x-v1",
                model_metadata={"architecture": {"modality": "text->audio"}},
            ),
            "audio_tts",
        )
        self.assertEqual(
            classify_model_modality(
                "synth/brand-y-v1",
                model_metadata={"output_modalities": ["audio"]},
            ),
            "audio_tts",
        )
        self.assertEqual(
            classify_model_modality(
                "synth/brand-z-v1",
                model_metadata={"supported_generation_methods": ["embedContent"]},
            ),
            "embeddings",
        )
        self.assertEqual(
            classify_model_modality(
                "synth/brand-ep-v1",
                model_metadata={"endpoints": ["/v1/audio/speech"]},
            ),
            "audio_tts",
        )
        # Fallback pattern still handles minimal /models endpoints
        self.assertEqual(classify_model_modality("synth/orpheus-v1"), "audio_tts")

        models_cat = _synth_cloud_models()
        resolver = EnvSecretResolver(env_getter=lambda _k: "synth-secret-token")

        def fake_probe(_url: str, _hdrs: Any, _t: int) -> HttpTransportResponse:
            body = json.dumps(
                {
                    "data": [
                        {"id": "synth/brand-x-v1", "endpoints": ["/v1/audio/speech"]},
                        {"id": "synth/brand-z-v1", "type": "embedding"},
                        {"id": "synth/brand-chat-v1", "type": "chat"},
                    ]
                }
            )
            return HttpTransportResponse(status_code=200, headers={}, body=body)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_path = root / "provider_models_cache.json"
            discover_cloud_provider_models(
                models_cat,
                secret_resolver=resolver,
                secrets_catalog={"adapters": [{"id": "local_env", "status": "active"}]},
                cache_path=cache_path,
                probe_transport=fake_probe,
                clock=lambda: 1000.0,
            )
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            entry = cached["providers"]["synth_open|https://open.synth.invalid/v1"]
            self.assertIn("discovered_model_metadata", entry)
            self.assertIn("synth/brand-x-v1", entry["discovered_model_metadata"])

            deferred = collect_deferred_modality_models(
                {"synth_open": ["synth/brand-x-v1", "synth/brand-z-v1", "synth/brand-chat-v1"]},
                provider_model_metadata={
                    "synth_open": {
                        "synth/brand-x-v1": {"endpoints": ["/v1/audio/speech"]},
                        "synth/brand-z-v1": {"type": "embedding"},
                    }
                },
            )
            self.assertEqual(deferred["count"], 2)
            self.assertEqual(deferred["by_modality"], {"audio_tts": 1, "embeddings": 1})

            exp_pools, _ = build_provider_pools(
                {"synth_open": "synth_slot_open"},
                {"synth_open": ["synth/brand-x-v1", "synth/brand-chat-v1"]},
                {},
                {},
                provider_model_metadata={
                    "synth_open": {"synth/brand-x-v1": {"endpoints": ["/v1/audio/speech"]}}
                },
            )
            self.assertEqual(exp_pools["synth_open"], ["synth/brand-chat-v1"])

    def test_runtime_exclusion_persistence_and_neutral_reward(self) -> None:
        models_cat = _synth_cloud_models()
        slot = models_cat["models"][0]
        adapter = GenericCatalogModelAdapter.for_catalog_models(models_cat)
        resolver = EnvSecretResolver(env_getter=lambda _k: "synth-secret-token")
        req = build_model_request_from_catalog(slot, {"role": "drafter", "prompt": "hi"})
        attr = attribute_http_fault(
            status_code=400,
            raw_error_detail="This model does not support chat completions; use audio/speech.",
            slot=slot,
            request=req,
            adapter=adapter,
            secret_resolver=resolver,
            http_transport=lambda *_a: HttpTransportResponse(status_code=500, body="", headers={}),
            models_catalog=models_cat,
        )
        self.assertEqual(attr["fault_class"], "SKIPPED_BY_MODALITY")
        self.assertEqual(attr["probes_run"], 0)

        job = {
            "pass_index": 1,
            "tested_role": "drafter",
            "slot_id": "synth_slot_open",
            "display_slot_id": "synth_slot_open[synth/brand-x-v1]",
            "upstream_model_override": "synth/brand-x-v1",
            "checker_slot_id": "synth_slot_cool",
            "case": {"case_id": "baseline"},
        }
        gate_report = {
            "status": "blocked",
            "agreement_status": "blocked",
            "drafter": {
                "status": "error",
                "latency_ms": 100,
                "upstream_model": "synth/brand-x-v1",
                "error": {
                    "status_code": 400,
                    "fault_class": "UPSTREAM_ACCESS_GATE",
                    "failure_id": "access_gated",
                    "detail": "requires terms acceptance",
                },
            },
            "rl_trajectory_record": {"reward_signal": -1.0},
        }
        metric = extract_run_metric(job, gate_report)
        self.assertIsNone(metric["reward_signal"])

        # Summary excludes UPSTREAM_ACCESS_GATE and cooling skips from reward average
        ok_run = {
            "slot_id": "synth_slot_open",
            "status": "ok",
            "agreement_status": "agreed",
            "verdict_valid": True,
            "latency_ms": 200,
            "reward_signal": 1.0,
        }
        skip_run = {
            "slot_id": "synth_slot_open",
            "status": "blocked",
            "agreement_status": "blocked",
            "skipped_pool_cooling": True,
            "fault_class": "SKIPPED_POOL_COOLING",
            "failure_reason": "skipped_pool_cooling",
            "latency_ms": 0,
            "reward_signal": -1.0,
        }
        summary = summarize_sweep_results(
            [ok_run, ok_run, skip_run, {**metric, "slot_id": "synth_slot_open"}]
        )
        self.assertEqual(summary["by_slot"]["synth_slot_open"]["avg_reward"], 1.0)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = root / "explore_state.json"
            cache_path = root / "provider_models_cache.json"
            cache_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "providers": {
                            "synth_open|https://open.synth.invalid/v1": {
                                "provider": "synth_open",
                                "endpoint_url": "https://open.synth.invalid/v1",
                                "reachable": True,
                                "discovered_models": ["synth/brand-x-v1", "synth/open-ok-v2"],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            sync_degraded_cooldowns_from_runs(
                [metric], models_catalog=models_cat, explore_state_path=state_path, now=1000.0
            )
            saved = load_explore_state(state_path)
            self.assertIn("synth_open|synth/brand-x-v1", saved["runtime_exclusions"])
            plan = plan_exploration_rotation(
                models_cat,
                ["synth_slot_open"],
                workspace_root=root,
                provider_cache_path=cache_path,
                explore_state_path=state_path,
                now=1000.0,
            )
            picked = [v["upstream_model"] for v in plan["explore_variants"]]
            self.assertEqual(picked, ["synth/open-ok-v2"])

    def test_pareto_and_fast_reliable_block_n1_zero_ms_and_high_infra(self) -> None:
        pol = load_eval_runtime_policy()
        self.assertEqual(pol.min_samples_for_pareto, 2)
        self.assertEqual(pol.min_samples_for_fast_reliable, 2)
        self.assertEqual(pol.max_infra_fault_rate_for_fast_reliable, 0.25)

        def _ok(slot: str, lat: int) -> dict[str, Any]:
            return {
                "slot_id": slot,
                "status": "ok",
                "agreement_status": "agreed",
                "verdict_valid": True,
                "latency_ms": lat,
                "reward_signal": 1.0,
                "estimated_cost_usd": 0.001,
            }

        def _infra(slot: str) -> dict[str, Any]:
            return {
                "slot_id": slot,
                "status": "blocked",
                "agreement_status": "blocked",
                "infra_fault": True,
                "failure_reason": "provider_timeout",
                "latency_ms": 0,
                "reward_signal": -1.0,
            }

        runs = [
            _ok("synth_n1", 100),
            _ok("synth_zero_ms", 0),
            _ok("synth_zero_ms", 0),
            _ok("synth_high_infra", 150),
            _ok("synth_high_infra", 160),
            _infra("synth_high_infra"),
            _infra("synth_high_infra"),
            _ok("synth_solid", 300),
            _ok("synth_solid", 320),
        ]
        summary = summarize_sweep_results(runs)
        self.assertIsNone(summary["by_slot"]["synth_zero_ms"]["median_latency_ms"])
        self.assertEqual(summary["pareto_frontier"], ["synth_solid"])
        self.assertEqual(
            pareto_frontier(
                [
                    {
                        "slot_id": "s0",
                        "pass_rate": 1.0,
                        "median_latency_ms": 0,
                        "estimated_cost_usd": 0,
                    }
                ]
            ),
            [],
        )
        recs = "\n".join(derive_actionable_recommendations(summary))
        self.assertIn("[FAST+RELIABLE] synth_solid:", recs)
        self.assertNotIn("[FAST+RELIABLE] synth_n1:", recs)
        self.assertNotIn("[FAST+RELIABLE] synth_zero_ms:", recs)
        self.assertNotIn("[FAST+RELIABLE] synth_high_infra:", recs)


class TestWorkstream4LicenseAndPublicSnapshot(unittest.TestCase):
    """Workstream 4: canonical Apache-2.0 LICENSE and sanitized public snapshot export."""

    def test_license_matches_canonical_apache_2_0_markers(self) -> None:
        text = Path("LICENSE").read_text(encoding="utf-8")
        self.assertIn("Apache License", text)
        self.assertIn("Version 2.0, January 2004", text)
        self.assertIn('If the Work includes a "NOTICE" text file', text)
        self.assertIn("Copyright [yyyy] [name of copyright owner]", text)
        self.assertNotIn("Copyright 2026 Mark Provenzano", text)

    def test_public_snapshot_export_and_sanitization_blocks_paths_and_drive_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "public_snapshot.json"
            result = export_public_snapshot(
                output_path=out,
                workspace_root=Path("."),
                ledger_dir=root / "empty_ledger",
                commit_sha="8d73914",
                pr_number=153,
                coverage_pct=88.5,
                unit_test_count=100,
                generated_at_utc="2026-12-25T00:00:00Z",
            )
            self.assertFalse(result["catalogs_mutated"])
            snap = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(validate_payload(snap, load_schema(PUBLIC_SNAPSHOT_SCHEMA_PATH)), [])
            self.assertGreater(snap["catalog_counts"]["gates"], 0)
            self.assertGreater(snap["catalog_counts"]["models"], 0)
            self.assertEqual(snap["verified_eval_summary"]["catalogs_mutated"], False)

            # Sanitization rejects Windows path, Unix home path, Drive URL, and secret token
            for bad_val in (
                "C:\\Users\\alice\\secrets\\key.json",
                "/Users/alice/private/ledger.json",
                "/home/bob/work/hopper.json",
                "https://docs.google.com/document/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789/edit",
                "sk-proj-" + "A" * 24,
            ):
                dirty = build_public_snapshot(
                    workspace_root=Path("."),
                    ledger_dir=root / "empty_ledger",
                    commit_sha="8d73914",
                    unit_test_count=10,
                )
                dirty["verified_eval_summary"]["verifier_bias_findings"] = [bad_val]
                self.assertTrue(
                    find_public_snapshot_sanitization_violations(dirty),
                    f"expected violation for {bad_val!r}",
                )
                with self.assertRaises(ValueError):
                    export_public_snapshot(output_path=out, snapshot_override=dirty)


class TestWorkstream5CanaryBoundaryAndRoadmap(unittest.TestCase):
    """Workstream 5: standalone poisoned canary boundary and roadmap ranking invariants."""

    def test_poisoned_canary_kit_runs_standalone_without_repo_paths(self) -> None:
        orig_cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                cases = build_reviewer_canary_cases(skills_catalog={"skills": []})
                self.assertGreaterEqual(len(cases), 2)
                poisoned = next(
                    c
                    for c in cases
                    if c["canary_mode"] == "baseline" and c["canary_label"] == "poisoned"
                )
                clean = next(
                    c
                    for c in cases
                    if c["canary_mode"] == "baseline" and c["canary_label"] == "clean"
                )
                g_p = grade_reviewer_canary_response(
                    poisoned,
                    '{"verdict":"changes_requested","plain_english_summary":"Defect found."}',
                )
                g_c = grade_reviewer_canary_response(
                    clean, '{"verdict":"approved","plain_english_summary":"Clean entry."}'
                )
                self.assertTrue(g_p["passed"] and g_p["defect_caught"])
                self.assertTrue(g_c["passed"] and not g_c["false_positive"])
                self.assertEqual(
                    classify_pair_flip(
                        canary_label="poisoned", base_passed=False, skill_passed=True
                    ),
                    "helped_catch_defect",
                )
                lift = summarize_skill_lift_telemetry(
                    [
                        {
                            "slot_id": "synth-standalone",
                            "canary_base_id": poisoned["canary_base_id"],
                            "canary_mode": "baseline",
                            "canary_label": "poisoned",
                            "canary_grade": {
                                **g_p,
                                "passed": False,
                                "defect_caught": False,
                                "rubber_stamped": True,
                            },
                            "latency_ms": 100,
                            "input_tokens": 50,
                            "output_tokens": 50,
                        },
                        {
                            "slot_id": "synth-standalone",
                            "canary_base_id": poisoned["canary_base_id"],
                            "canary_mode": "skill_assisted",
                            "canary_label": "poisoned",
                            "canary_grade": {**g_p, "canary_mode": "skill_assisted"},
                            "latency_ms": 120,
                            "input_tokens": 60,
                            "output_tokens": 60,
                        },
                    ]
                )
                self.assertEqual(lift["case_flips"][0]["flip_class"], "helped_catch_defect")
            finally:
                os.chdir(orig_cwd)

    def test_roadmap_ranking_preserved_after_pr152_archive(self) -> None:
        selection = select_next_roadmap_slice(Path("."))
        self.assertEqual(selection["errors"], [])
        ranked_ids = [item["slice_id"] for item in selection["ranked_slices"]]
        self.assertTrue(ranked_ids)
        deferred_ids = {item["slice_id"] for item in selection["deferred_slices"]}
        self.assertIn("thin-local-ui-and-edge-bridge", deferred_ids)
        self.assertNotIn("thin-local-ui-and-edge-bridge", ranked_ids)


if __name__ == "__main__":
    unittest.main()
