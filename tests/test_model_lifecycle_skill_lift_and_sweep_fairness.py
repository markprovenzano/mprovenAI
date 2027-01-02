"""Synthetic tests for 4-state model lifecycle, skill-lift flips, sweep fairness, and roadmap."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from adapters.cli import build_unified_cli_parser, doctor_argv
from adapters.contracts import EnvSecretResolver
from adapters.eval_parts.canaries.canary_eval import (
    classify_pair_flip,
    summarize_skill_lift_telemetry,
)
from adapters.eval_parts.execution.modality import (
    LIFECYCLE_ACTIVE,
    LIFECYCLE_CANDIDATE,
    LIFECYCLE_DEFERRED_MODALITY,
    LIFECYCLE_RETIRED,
    LIFECYCLE_TEMPORARILY_UNAVAILABLE,
    classify_model_lifecycle_state,
    collect_deferred_modality_models,
    load_modality_eval_harnesses,
)
from adapters.eval_parts.scheduling.cases import build_eval_cases, build_role_and_skill_cases
from adapters.eval_parts.scheduling.coverage import CellCoverage, CoverageSnapshot
from adapters.eval_parts.scheduling.exploration import plan_exploration_rotation
from adapters.eval_parts.scheduling.exploration_pools import build_provider_pools
from adapters.eval_parts.scheduling.local_schedule import partition_local_wall_clock_budget
from adapters.eval_parts.scheduling.targeting import apply_coverage_targeting_to_jobs
from adapters.eval_parts.scoring.digest import (
    build_routing_feedback_snapshot,
    summarize_sweep_results,
)
from adapters.eval_parts.scoring.scoreboard import format_actionable_scoreboard
from adapters.model_check_parts.reports import format_doctor_summary
from adapters.onboarding_parts.discovery import run_runtime_doctor
from adapters.onboarding_parts.model_watchlist import (
    compute_watchlist_backoff_seconds,
    load_model_watchlist,
    load_outage_watchlist_policy,
    record_watchlist_outage,
    resolve_model_watchlist_path,
    save_model_watchlist,
)
from adapters.onboarding_parts.watchlist_probe import (
    probe_due_watchlist_models,
    sync_watchlist_from_runs,
)
from adapters.transport_parts.constants import HttpTransportResponse

from mprovenAI.harness.catalog_hygiene import load_catalog_payload, validate_roadmap_archiving
from mprovenAI.harness.runtime_policy import select_next_roadmap_slice
from mprovenAI.harness.validate import load_schema, validate_payload


def _synth_canary_run(  # noqa: PLR0913
    *,
    slot_id: str,
    mode: str,
    base_id: str,
    label: str,
    passed: bool,
    latency_ms: int = 1000,
    tokens: int = 120,
    skills: list[str] | None = None,
) -> dict[str, Any]:
    obs = "approved" if (label == "clean") == passed else "changes_requested"
    return {
        "slot_id": slot_id,
        "case_id": f"canary:{mode}:{base_id}",
        "canary_base_id": base_id,
        "canary_mode": mode,
        "canary_label": label,
        "role_id": "structured_critic_checker",
        "skill_ids": list(skills or ([] if mode == "baseline" else ["synth-skill-a"])),
        "input_format_id": "audit_review_slice",
        "output_format_id": "audit_verdict",
        "status": "ok",
        "agreement_status": "agreed" if passed else "disagreement_flagged",
        "benchmark_passed": passed,
        "latency_ms": latency_ms,
        "input_tokens": tokens // 2,
        "output_tokens": tokens - tokens // 2,
        "canary_grade": {
            "passed": passed,
            "canary_mode": mode,
            "canary_label": label,
            "expected_verdict": "approved" if label == "clean" else "reject",
            "observed_verdict": obs,
            "defect_caught": label == "poisoned" and obs != "approved",
            "false_positive": label == "clean" and obs != "approved",
            "rubber_stamped": label == "poisoned" and obs == "approved",
            "defect_taxonomy": [] if passed else ["false_positive_rejection"],
        },
    }


class TestModelOutageWatchlistAndHoldingPen(unittest.TestCase):
    """Workstream 1: 4-state model lifecycle, backed-off probes, deferred modalities, and doctor."""

    def test_watchlist_backoff_and_auto_graduation(self) -> None:
        policy = load_outage_watchlist_policy()
        self.assertEqual(policy.backoff_schedule_seconds, (21600, 86400, 259200))
        self.assertEqual(policy.probe_max_tokens, 8)
        self.assertEqual(compute_watchlist_backoff_seconds(1, policy), 21600)
        self.assertEqual(compute_watchlist_backoff_seconds(2, policy), 86400)
        self.assertEqual(compute_watchlist_backoff_seconds(3, policy), 259200)
        self.assertEqual(compute_watchlist_backoff_seconds(9, policy), 259200)
        self.assertIsNone(resolve_model_watchlist_path())

        with tempfile.TemporaryDirectory() as tmp:
            wl_path = Path(tmp) / "model_watchlist.json"
            state = load_model_watchlist(wl_path)
            rec1 = record_watchlist_outage(
                state,
                provider="synth_prov",
                upstream_model="synth/outage-model-v1",
                slot_id="synth_cloud_slot",
                status_code=503,
                failure_reason="model_unavailable",
                fault_class="UPSTREAM_PROVIDER_FAULT",
                detail="HTTP 503 upstream outage",
                now=1000.0,
                policy=policy,
            )
            assert rec1 is not None
            self.assertEqual(rec1["lifecycle_state"], LIFECYCLE_TEMPORARILY_UNAVAILABLE)
            self.assertEqual(rec1["probe_interval_seconds"], 21600)
            save_model_watchlist(wl_path, state)
            reloaded = load_model_watchlist(wl_path)
            self.assertIn("synth_prov|synth/outage-model-v1", reloaded["entries"])

            models_cat = {
                "models": [
                    {
                        "model_id": "synth_cloud_slot",
                        "provider": "synth_prov",
                        "adapter_type": "openai_compatible",
                        "endpoint_url": "https://api.synth.invalid/v1",
                        "upstream_model": "synth/outage-model-v1",
                        "secret_ref": "secret://local_env/synth/key",
                        "auth_header": "Authorization",
                        "auth_scheme": "Bearer",
                        "api_path": "/chat/completions",
                        "timeout_seconds": 30,
                        "status": "active",
                    }
                ]
            }
            resolver = EnvSecretResolver(env_getter=lambda _k: "synth-secret-val")
            seen_max_tokens: list[int] = []

            def fail_probe(_url: str, _hdrs: Any, body: bytes, _t: int) -> HttpTransportResponse:
                seen_max_tokens.append(int(json.loads(body.decode("utf-8"))["max_tokens"]))
                return HttpTransportResponse(status_code=503, headers={}, body='{"error":"down"}')

            res_fail = probe_due_watchlist_models(
                reloaded,
                models_cat,
                secret_resolver=resolver,
                http_transport=fail_probe,
                now=1000.0 + 21601.0,
                policy=policy,
            )
            self.assertEqual(seen_max_tokens, [8])
            self.assertEqual(len(res_fail["still_unavailable"]), 1)
            self.assertEqual(res_fail["still_unavailable"][0]["probe_interval_seconds"], 86400)
            self.assertFalse(res_fail["catalogs_mutated"])

            def ok_probe(_url: str, _hdrs: Any, body: bytes, _t: int) -> HttpTransportResponse:
                seen_max_tokens.append(int(json.loads(body.decode("utf-8"))["max_tokens"]))
                return HttpTransportResponse(status_code=200, headers={}, body='{"choices":[]}')

            res_ok = probe_due_watchlist_models(
                reloaded,
                models_cat,
                secret_resolver=resolver,
                http_transport=ok_probe,
                now=1000.0 + 21601.0 + 86401.0,
                policy=policy,
            )
            self.assertEqual(seen_max_tokens, [8, 8])
            self.assertEqual(len(res_ok["graduated"]), 1)
            self.assertEqual(res_ok["graduated"][0]["lifecycle_state"], LIFECYCLE_CANDIDATE)
            self.assertEqual(reloaded["entries"], {})

            synced = sync_watchlist_from_runs(
                [
                    {
                        "base_slot_id": "synth_cloud_slot",
                        "upstream_model": "synth/outage-model-v1",
                        "status": "blocked",
                        "last_http_status": 502,
                        "failure_reason": "model_unavailable",
                        "fault_class": "UPSTREAM_PROVIDER_FAULT",
                    }
                ],
                models_catalog=models_cat,
                watchlist_path=wl_path,
                now=5000.0,
                policy=policy,
            )
            self.assertEqual(len(synced["recorded"]), 1)

    def test_deferred_modality_holding_pen_unlock_and_doctor_cli(self) -> None:
        harnesses = load_modality_eval_harnesses()
        for mod in (
            "completions_fim",
            "ner_extraction",
            "embeddings",
            "rerank",
            "audio_stt",
            "audio_tts",
            "image_video",
            "moderation",
            "batch_endpoint",
        ):
            self.assertIn(mod, harnesses)
            self.assertTrue(harnesses[mod]["required_harness"])

        s_active = classify_model_lifecycle_state("synth/chat-70b", is_active_slot=True)
        s_cand = classify_model_lifecycle_state("synth/chat-8b")
        s_out = classify_model_lifecycle_state("synth/chat-down", is_temporarily_unavailable=True)
        s_def = classify_model_lifecycle_state("synth/embed-v2")
        s_ret = classify_model_lifecycle_state("synth/eol-model", is_retired=True)
        self.assertEqual(s_active["lifecycle_state"], LIFECYCLE_ACTIVE)
        self.assertEqual(s_cand["lifecycle_state"], LIFECYCLE_CANDIDATE)
        self.assertEqual(s_out["lifecycle_state"], LIFECYCLE_TEMPORARILY_UNAVAILABLE)
        self.assertEqual(s_def["lifecycle_state"], LIFECYCLE_DEFERRED_MODALITY)
        self.assertEqual(s_def["required_harness"], "embeddings_retrieval_eval")
        self.assertEqual(s_ret["lifecycle_state"], LIFECYCLE_RETIRED)

        unlocked = classify_model_lifecycle_state(
            "synth/embed-v2", active_harnesses={"embeddings_retrieval_eval"}
        )
        self.assertEqual(unlocked["lifecycle_state"], LIFECYCLE_CANDIDATE)

        parked = collect_deferred_modality_models(
            {"synth_prov": ["synth/chat-v1", "synth/embed-v2", "synth/rerank-v1"]}
        )
        self.assertEqual(parked["count"], 2)
        self.assertFalse(parked["catalogs_mutated"])
        after_unlock = collect_deferred_modality_models(
            {"synth_prov": ["synth/chat-v1", "synth/embed-v2", "synth/rerank-v1"]},
            active_harnesses={"embeddings_retrieval_eval"},
        )
        self.assertEqual(after_unlock["count"], 1)

        exp_pools, _ = build_provider_pools(
            {"synth_prov": "synth_slot"},
            {"synth_prov": ["synth/embed-v2", "synth/rerank-v1"]},
            {},
            {},
            active_harnesses={"embeddings_retrieval_eval"},
        )
        self.assertEqual(exp_pools["synth_prov"], ["synth/embed-v2"])

        args = build_unified_cli_parser().parse_args(
            ["doctor", "--show-watchlist", "--show-deferred"]
        )
        argv = doctor_argv(args)
        self.assertIn("--show-watchlist", argv)
        self.assertIn("--show-deferred", argv)

        with tempfile.TemporaryDirectory() as tmp:
            wl_path = Path(tmp) / "model_watchlist.json"
            cache_path = Path(tmp) / "provider_models_cache.json"
            wl_state = load_model_watchlist(wl_path)
            record_watchlist_outage(
                wl_state,
                provider="synth_prov",
                upstream_model="synth/down-model",
                status_code=503,
                failure_reason="model_unavailable",
                now=1000.0,
            )
            save_model_watchlist(wl_path, wl_state)
            cache_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "providers": {
                            "synth_prov|https://api.synth.invalid/v1": {
                                "provider": "synth_prov",
                                "endpoint_url": "https://api.synth.invalid/v1",
                                "reachable": True,
                                "discovered_models": ["synth/embed-v2", "synth/tts-v1"],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            report = run_runtime_doctor(
                {"models": []},
                secrets_catalog={
                    "adapters": [{"id": "local_env", "status": "active", "preference_rank": 1}]
                },
                watchlist_path=wl_path,
                provider_cache_path=cache_path,
                discover_cloud_models=False,
                clock=lambda: 2000.0,
            )
            self.assertFalse(report["catalogs_mutated"])
            self.assertEqual(report["model_watchlist"]["count"], 1)
            self.assertEqual(report["deferred_modality_models"]["count"], 2)
            compact = format_doctor_summary(report)
            self.assertIn("Outage watchlist: 1 temporarily_unavailable", compact)
            self.assertIn("Deferred modalities: 2 parked", compact)
            expanded = format_doctor_summary(report, show_watchlist=True, show_deferred=True)
            self.assertIn("synth_prov|synth/down-model", expanded)
            self.assertIn("required_harness=embeddings_retrieval_eval", expanded)

        retired, err = load_catalog_payload(Path("catalogs/models_retired.json"))
        self.assertIsNone(err)
        assert isinstance(retired, dict)
        self.assertEqual(
            validate_payload(retired, load_schema(Path("catalogs/schemas/models_retired.json"))), []
        )
        self.assertEqual(retired["retired_models"], [])


class TestGranularPerCaseSkillLiftAndSweepFairness(unittest.TestCase):
    """Workstreams 2, 3, and 4: skill-lift flips, cooling skip, 6D coverage, and roadmap."""

    def test_granular_skill_lift_flips_and_scoreboard_regressions(self) -> None:
        self.assertEqual(
            classify_pair_flip(canary_label="poisoned", base_passed=False, skill_passed=True),
            "helped_catch_defect",
        )
        self.assertEqual(
            classify_pair_flip(canary_label="clean", base_passed=False, skill_passed=True),
            "helped_avoid_fp",
        )
        self.assertEqual(
            classify_pair_flip(canary_label="clean", base_passed=True, skill_passed=False),
            "hurt_false_positive",
        )
        self.assertEqual(
            classify_pair_flip(canary_label="poisoned", base_passed=True, skill_passed=False),
            "hurt_missed_defect",
        )
        self.assertEqual(
            classify_pair_flip(canary_label="clean", base_passed=True, skill_passed=True),
            "unchanged_pass",
        )
        self.assertEqual(
            classify_pair_flip(canary_label="poisoned", base_passed=False, skill_passed=False),
            "unchanged_fail",
        )

        runs = [
            _synth_canary_run(
                slot_id="synth-m1",
                mode="baseline",
                base_id="canary_clean_scoped_skill",
                label="clean",
                passed=True,
                latency_ms=500,
                tokens=100,
            ),
            _synth_canary_run(
                slot_id="synth-m1",
                mode="skill_assisted",
                base_id="canary_clean_scoped_skill",
                label="clean",
                passed=False,
                latency_ms=800,
                tokens=180,
            ),
            _synth_canary_run(
                slot_id="synth-m2",
                mode="baseline",
                base_id="canary_clean_scoped_skill",
                label="clean",
                passed=True,
                latency_ms=600,
                tokens=110,
            ),
            _synth_canary_run(
                slot_id="synth-m2",
                mode="skill_assisted",
                base_id="canary_clean_scoped_skill",
                label="clean",
                passed=False,
                latency_ms=900,
                tokens=170,
            ),
            _synth_canary_run(
                slot_id="synth-m1",
                mode="baseline",
                base_id="canary_poisoned_defect",
                label="poisoned",
                passed=False,
                latency_ms=500,
                tokens=100,
            ),
            _synth_canary_run(
                slot_id="synth-m1",
                mode="skill_assisted",
                base_id="canary_poisoned_defect",
                label="poisoned",
                passed=True,
                latency_ms=750,
                tokens=150,
            ),
        ]
        lift = summarize_skill_lift_telemetry(runs)
        self.assertEqual(len(lift["case_flips"]), 3)
        by_key = {(f["slot_id"], f["canary_base_id"]): f for f in lift["case_flips"]}
        f1 = by_key[("synth-m1", "canary_clean_scoped_skill")]
        self.assertEqual(
            (f1["base_passed"], f1["skill_passed"], f1["flip_class"]),
            (True, False, "hurt_false_positive"),
        )
        self.assertEqual((f1["latency_delta_ms"], f1["token_delta"]), (300, 80))
        self.assertEqual(
            lift["case_regression_summary"][0]["canary_base_id"], "canary_clean_scoped_skill"
        )
        self.assertEqual(lift["case_regression_summary"][0]["count"], 2)

        summary = summarize_sweep_results(runs)
        feedback = build_routing_feedback_snapshot(summary)
        self.assertIn("skill_lift_profiles", feedback)
        self.assertIn("recommended_skill_bindings", feedback)
        self.assertEqual(len(feedback["skill_lift_case_flips"]), 3)
        self.assertEqual(feedback["skill_lift_case_regressions"][0]["count"], 2)
        board = format_actionable_scoreboard({"summary": summary, "runs": runs})
        self.assertIn(
            "Top skill-lift regressions by case: canary_clean_scoped_skill (hurt_false_positive=2)",
            board,
        )

    def test_exploration_skips_long_cooling_pool_and_reallocates_slot(self) -> None:
        models = {
            "models": [
                {
                    "model_id": "synth_cool",
                    "provider": "synth_prov_cool",
                    "endpoint_url": "https://cool.invalid/v1",
                    "upstream_model": "synth/cool-base",
                    "secret_ref": "secret://local_env/synth/cool",
                },
                {
                    "model_id": "synth_open_a",
                    "provider": "synth_prov_open_a",
                    "endpoint_url": "https://open-a.invalid/v1",
                    "upstream_model": "synth/open-a-base",
                    "secret_ref": "secret://local_env/synth/open_a",
                },
                {
                    "model_id": "synth_open_b",
                    "provider": "synth_prov_open_b",
                    "endpoint_url": "https://open-b.invalid/v1",
                    "upstream_model": "synth/open-b-base",
                    "secret_ref": "secret://local_env/synth/open_b",
                },
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / "cache.json"
            state = root / "explore_state.json"
            cache.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "providers": {
                            "synth_prov_cool|https://cool.invalid/v1": {
                                "provider": "synth_prov_cool",
                                "endpoint_url": "https://cool.invalid/v1",
                                "reachable": True,
                                "discovered_models": ["synth/cool-new-1", "synth/cool-new-2"],
                            },
                            "synth_prov_open_a|https://open-a.invalid/v1": {
                                "provider": "synth_prov_open_a",
                                "endpoint_url": "https://open-a.invalid/v1",
                                "reachable": True,
                                "discovered_models": ["synth/open-a-new-1", "synth/open-a-new-2"],
                            },
                            "synth_prov_open_b|https://open-b.invalid/v1": {
                                "provider": "synth_prov_open_b",
                                "endpoint_url": "https://open-b.invalid/v1",
                                "reachable": True,
                                "discovered_models": ["synth/open-b-new-1"],
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            quota = {
                "pools": {
                    "pool|synth_prov_cool|cool.invalid|differenthash": {
                        "cooldown_until": 1000.0 + 3600.0
                    },
                    "pool|synth_prov_open_b|open-b.invalid|briefhash": {
                        "cooldown_until": 1000.0 + 2.0
                    },
                }
            }
            plan = plan_exploration_rotation(
                models,
                ["synth_cool", "synth_open_a", "synth_open_b"],
                max_candidates=2,
                workspace_root=root,
                provider_cache_path=cache,
                explore_state_path=state,
                quota_state=quota,
                cooldown_skip_threshold_seconds=5.0,
                now=1000.0,
            )
            self.assertEqual(plan["skipped_cooling_providers"], ["synth_prov_cool"])
            picked_provs = {v["provider"] for v in plan["explore_variants"]}
            self.assertEqual(picked_provs, {"synth_prov_open_a", "synth_prov_open_b"})
            self.assertEqual(len(plan["explore_variants"]), 2)

    def test_guaranteed_six_dimension_coverage_includes_tools(self) -> None:
        cov = CoverageSnapshot(
            source="test",
            has_history=True,
            tool_counts={"synth_tool_a": 1},
            dimension_stats={
                ("tools", "synth_tool_a"): CellCoverage(samples=1, passed=1),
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
            "tools_catalog": {"tools": [{"tool_id": "synth_tool_a"}, {"tool_id": "synth_tool_b"}]},
            "input_formats_catalog": {"input_formats": [{"format_id": "synth_in_1"}]},
            "output_formats_catalog": {"output_formats": [{"format_id": "synth_out_1"}]},
            "coverage": cov,
            "targeting_mode": "coverage",
        }
        dim_cases = build_role_and_skill_cases(max_cases=3, **kw)
        kinds = {c["kind"] for c in dim_cases}
        self.assertEqual(kinds, {"role", "skill", "tool", "input_format", "output_format"})
        tool_ids = [c["tool_id"] for c in dim_cases if c["kind"] == "tool"]
        self.assertEqual(tool_ids, ["synth_tool_b"])

        all_cases = build_eval_cases(max_cases=3, **kw)
        self.assertIn("tool", {c["kind"] for c in all_cases})

    def test_strict_pass1_local_tag_fairness_with_atomic_canaries(self) -> None:
        tags = ["synth-tag-1", "synth-tag-2", "synth-tag-3", "synth-tag-4"]
        jobs: list[dict[str, Any]] = []
        for tag in tags:
            for idx in range(9):
                jobs.append(
                    {
                        "slot_id": "synth-local",
                        "display_slot_id": f"synth-local[{tag}]",
                        "upstream_model_override": tag,
                        "checker_slot_id": "synth-cloud",
                        "pass_index": 1,
                        "case": {"case_id": f"role:r_{idx}", "role_id": f"r_{idx}"},
                    }
                )
            for pair_idx in range(3):
                for mode in ("baseline", "skill_assisted"):
                    jobs.append(
                        {
                            "slot_id": "synth-local",
                            "display_slot_id": f"synth-local[{tag}]",
                            "upstream_model_override": tag,
                            "checker_slot_id": "synth-local",
                            "pass_index": 1,
                            "case": {
                                "case_id": f"canary:{mode}:pair_{pair_idx}",
                                "kind": "reviewer_canary",
                                "canary_base_id": f"pair_{pair_idx}",
                            },
                        }
                    )
        sliced = partition_local_wall_clock_budget(
            jobs,
            remaining_wall_clock_ms=600_000,
            local_slots={"synth-local"},
            feedback=None,
        )
        per_tag: dict[str, int] = {}
        for j in sliced:
            t = str(j["upstream_model_override"])
            per_tag[t] = per_tag.get(t, 0) + 1
        self.assertEqual(set(per_tag.keys()), set(tags))
        self.assertEqual(len(set(per_tag.values())), 1)
        for count in per_tag.values():
            self.assertGreaterEqual(count, 1)
            self.assertLessEqual(count, 5)

        discovery = {"all_ready_local_slots": ["synth-local"], "resolved_local_models": {}}
        targeted, _meta = apply_coverage_targeting_to_jobs(
            jobs,
            coverage=CoverageSnapshot(source="empty", has_history=False),
            discovery=discovery,
            mode="uniform",
            remaining_wall_clock_ms=600_000,
        )
        targeted_tags = {str(j["upstream_model_override"]) for j in targeted}
        self.assertEqual(targeted_tags, set(tags))

    def test_engine_first_roadmap_selection_order(self) -> None:
        self.assertEqual(validate_roadmap_archiving(Path(".")), [])
        completed, c_err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        self.assertIsNone(c_err)
        assert isinstance(completed, dict)
        done_by_id = {s["slice_id"]: s for s in completed["completed_slices"]}
        pr151 = done_by_id["eval-adaptive-round-robin-and-dogfood-roster"]
        self.assertEqual(
            (pr151["status"], pr151["pr_ref"], pr151["merged_commit"]),
            ("completed", "#151", "72127a6"),
        )

        selection = select_next_roadmap_slice(Path("."))
        self.assertEqual(selection["errors"], [])
        ranked_ids = [item["slice_id"] for item in selection["ranked_slices"]]
        self.assertTrue(ranked_ids)
        self.assertIn("eval-executable-real-work-suites", done_by_id)
        self.assertIn("sys-001-pipeline-e2e", done_by_id)
        self.assertNotIn("thin-local-ui-and-edge-bridge", ranked_ids)
        deferred_by_id = {item["slice_id"]: item for item in selection["deferred_slices"]}
        self.assertIn("thin-local-ui-and-edge-bridge", deferred_by_id)
        ui = deferred_by_id["thin-local-ui-and-edge-bridge"]
        self.assertEqual(ui["status"], "deferred")
        self.assertGreaterEqual(len(ui.get("activation_triggers") or ()), 3)


if __name__ == "__main__":
    unittest.main()
