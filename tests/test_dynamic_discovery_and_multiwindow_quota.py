"""Synthetic tests for dynamic discovery, 6D coverage, VRAM routing, multi-window quota, & gates."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

from adapters.analytics_parts.backend import apply_schema, connect_warehouse
from adapters.analytics_parts.project import project_eval_analytics
from adapters.eval_parts.execution.pool_constraints import (
    constrained_pool_keys_from_catalog,
    dynamic_slot_pool_concurrency,
)
from adapters.eval_parts.scheduling.cases import build_eval_cases
from adapters.eval_parts.scheduling.coverage import (
    CellCoverage,
    CoverageSnapshot,
    load_eval_coverage,
)
from adapters.eval_parts.scheduling.discovery_allocation import (
    AUTO_EXPLORE_SPLIT,
    compute_dynamic_discovery_allocation,
)
from adapters.eval_parts.scheduling.exploration import (
    DEFAULT_EXPLORE_SPLIT,
    plan_exploration_rotation,
)
from adapters.eval_parts.scheduling.exploration_pools import format_exploration_line
from adapters.eval_parts.scheduling.local_schedule import partition_local_wall_clock_budget
from adapters.eval_parts.scheduling.targeting import (
    apply_coverage_targeting_to_jobs,
    format_targeting_and_vram_lines,
)
from adapters.eval_parts.scoring.checker_scoring import (
    estimate_vram_eviction_penalty_ms,
    rank_checker_candidates,
)
from adapters.eval_parts.scoring.digest import (
    build_routing_feedback_snapshot,
    summarize_sweep_results,
)
from adapters.eval_parts.scoring.scoreboard import format_actionable_scoreboard
from adapters.model_check_parts.reviewer_routing import select_cross_provider_reviewers
from adapters.model_check_parts.routing import (
    effective_expected_latency_ms,
    rank_candidates_with_feedback,
    recommended_skills_for_slot,
)
from adapters.onboarding_parts.local_vram import parse_ollama_ps_entries
from adapters.quota_parts.buckets import BucketState
from adapters.quota_parts.governor import QuotaGovernor
from adapters.quota_parts.policy import AimdPolicy
from adapters.quota_parts.trickle import compute_trickle_interval_seconds
from adapters.quota_parts.windows import (
    expire_stale_headroom_fields,
    is_persisted_headroom_fresh,
    normalize_quota_windows,
)

from mprovenAI.harness.code_check_rules.policy_cap_gate import uncataloged_policy_cap_check


def _synth_policy() -> AimdPolicy:
    return AimdPolicy(
        additive_increase_step=1,
        multiplicative_decrease_factor=0.5,
        min_concurrency=1,
        max_concurrency=6,
        default_cooldown_seconds=10,
        header_name_patterns=("x-ratelimit-*", "retry-after"),
        low_headroom_ratio=0.15,
        rpm_per_concurrency_unit=15,
        max_trickle_interval_seconds=15.0,
    )


class TestDynamicDiscoveryAllocation(unittest.TestCase):
    """Workstream 1: dynamic coverage-gap discovery allocation replacing static 80/15/5."""

    def test_auto_split_expands_across_untested_providers_and_tapers_with_maturity(self) -> None:
        self.assertEqual(DEFAULT_EXPLORE_SPLIT, AUTO_EXPLORE_SPLIT)
        providers = [f"synth-prov-{i}" for i in range(6)]
        explore_pools = {p: [f"synth-model-{p}-{j}" for j in range(100)] for p in providers}
        base_map = {p: f"synth-slot-{p}" for p in providers}
        est_slots = list(base_map.values())
        slot_ups = {sid: f"synth-base-{sid}" for sid in est_slots}

        cold_cov = CoverageSnapshot(source="synthetic", has_history=True)
        for sid, up in slot_ups.items():
            cold_cov.slot_stats[sid] = CellCoverage(samples=8, passed=8)
            cold_cov.cell_stats[(sid, up.lower(), "", "")] = CellCoverage(samples=8, passed=8)

        alloc_cold = compute_dynamic_discovery_allocation(
            explore_pools,
            {},
            base_map,
            established_slots=est_slots,
            slot_upstreams=slot_ups,
            coverage=cold_cov,
            max_candidates=6,
            established_count=6,
        )
        self.assertEqual(alloc_cold["allocation_mode"], "dynamic")
        self.assertEqual(alloc_cold["explore_cap"], 6)
        self.assertGreater(alloc_cold["discovery_share"], 0.5)
        self.assertEqual(alloc_cold["zero_sample_targets"], 600)
        self.assertEqual(alloc_cold["benched_proven_items"], 6)

        mature_cov = CoverageSnapshot(source="synthetic", has_history=True)
        for p, models in explore_pools.items():
            sid = base_map[p]
            mature_cov.slot_stats[sid] = CellCoverage(samples=10, passed=10)
            for mid in models:
                mature_cov.model_counts[(sid, mid.lower())] = 12
        alloc_mature = compute_dynamic_discovery_allocation(
            explore_pools,
            {},
            base_map,
            established_slots=est_slots,
            slot_upstreams=slot_ups,
            coverage=mature_cov,
            max_candidates=6,
            established_count=6,
        )
        self.assertEqual(alloc_mature["zero_sample_targets"], 0)
        self.assertLess(alloc_mature["discovery_share"], alloc_cold["discovery_share"])
        self.assertLess(alloc_mature["explore_cap"], alloc_cold["explore_cap"])

    def test_build_exploration_plan_auto_vs_manual_override_and_report_visibility(self) -> None:
        models_catalog = {
            "models": [
                {
                    "model_id": f"synth-slot-{i}",
                    "provider": f"synth-prov-{i}",
                    "adapter_type": "openai_compatible",
                    "upstream_model": f"synth-base-{i}",
                    "endpoint_url": f"https://prov-{i}.invalid/v1",
                    "status": "active",
                }
                for i in range(6)
            ]
        }
        cache_payload = {
            "providers": {
                f"synth-prov-{i}": {
                    "provider": f"synth-prov-{i}",
                    "reachable": True,
                    "discovered_models": [f"synth-chal-{i}-{j}" for j in range(10)],
                }
                for i in range(6)
            }
        }
        ready_slots = [f"synth-slot-{i}" for i in range(6)]
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "provider_models_cache.json"
            state_path = Path(tmp) / "explore_state.json"
            cache_path.write_text(json.dumps(cache_payload), encoding="utf-8")
            plan_auto = plan_exploration_rotation(
                models_catalog,
                ready_slots,
                established_count=6,
                max_candidates=6,
                max_per_provider=1,
                split_spec=AUTO_EXPLORE_SPLIT,
                provider_cache_path=cache_path,
                explore_state_path=state_path,
                quota_state={},
                established_slots=ready_slots,
            )
            self.assertEqual(plan_auto["allocation_mode"], "dynamic")
            self.assertEqual(len(plan_auto["explore_variants"]), 6)
            exp_line = format_exploration_line({"exploration": plan_auto})
            assert exp_line is not None
            self.assertIn("discovery_share=", exp_line)
            self.assertIn("zero_sample_targets=", exp_line)

            plan_manual = plan_exploration_rotation(
                models_catalog,
                ready_slots,
                established_count=6,
                max_candidates=6,
                max_per_provider=1,
                split_spec="80/15/5",
                provider_cache_path=cache_path,
                explore_state_path=state_path,
                quota_state={},
                established_slots=ready_slots,
            )
            self.assertEqual(plan_manual["allocation_mode"], "manual")
            self.assertEqual(len(plan_manual["explore_variants"]), 1)

    def test_zero_sample_challenger_and_local_tag_interleave_ahead_of_sampled_weak_cells(
        self,
    ) -> None:
        cov = CoverageSnapshot(source="synthetic", has_history=True)
        cov.slot_stats["synth-weak"] = CellCoverage(samples=4, passed=1)
        cov.cell_stats[("synth-weak", "synth-weak-m", "planner", "")] = CellCoverage(
            samples=4, passed=1
        )
        cov.slot_stats["synth-proven"] = CellCoverage(samples=8, passed=8)
        cov.cell_stats[("synth-proven", "synth-proven-m", "planner", "")] = CellCoverage(
            samples=8, passed=8
        )
        jobs = [
            {
                "slot_id": "synth-proven",
                "display_slot_id": "synth-proven",
                "pass_index": 1,
                "case": {"case_id": "role:planner", "role_id": "planner"},
            },
            {
                "slot_id": "synth-proven",
                "display_slot_id": "synth-proven",
                "pass_index": 1,
                "case": {"case_id": "role:planner", "role_id": "planner"},
            },
            {
                "slot_id": "synth-weak",
                "display_slot_id": "synth-weak",
                "pass_index": 1,
                "case": {"case_id": "role:planner", "role_id": "planner"},
            },
            {
                "slot_id": "synth-base",
                "display_slot_id": "synth-base[synth-chal-0]",
                "upstream_model_override": "synth-chal-0",
                "is_exploration_variant": True,
                "pass_index": 1,
                "case": {"case_id": "role:planner", "role_id": "planner"},
            },
            {
                "slot_id": "synth-local",
                "display_slot_id": "synth-local[synth-tag-new]",
                "upstream_model_override": "synth-tag-new",
                "pass_index": 1,
                "case": {"case_id": "role:planner", "role_id": "planner"},
            },
        ]
        ordered, summary = apply_coverage_targeting_to_jobs(
            jobs,
            coverage=cov,
            discovery={
                "slot_upstream_models": {
                    "synth-proven": "synth-proven-m",
                    "synth-weak": "synth-weak-m",
                    "synth-base": "synth-base-m",
                    "synth-local": "synth-tag-old",
                },
                "local_slots": ["synth-local"],
            },
            mode="coverage",
        )
        first_two = [j["display_slot_id"] for j in ordered[:2]]
        self.assertEqual(
            set(first_two),
            {"synth-base[synth-chal-0]", "synth-local[synth-tag-new]"},
        )
        self.assertEqual(ordered[2]["display_slot_id"], "synth-weak")
        self.assertEqual(summary["zero_sample_targets"], 2)
        self.assertEqual(summary["benched_proven_items"], 1)
        targeting_text = "\n".join(format_targeting_and_vram_lines({"targeting": summary}, {}))
        self.assertIn("zero_sample_targets=2", targeting_text)
        board = format_actionable_scoreboard(
            {
                "sweep_mode": "eval_sweep",
                "runs_completed": 1,
                "cases_count": 1,
                "passes": 1,
                "targeting": summary,
                "exploration": {
                    "enabled": True,
                    "allocation_mode": "dynamic",
                    "discovery_share": 0.65,
                    "zero_sample_targets": 2,
                    "benched_proven_items": 1,
                    "explore_variants": [{"slot_id": "synth-base", "provider": "synth-p"}],
                },
                "summary": {"by_slot": {}},
            }
        )
        self.assertIn("discovery_share=65%", board)
        self.assertIn("benched_proven_items=1", board)


class TestSixDimensionCatalogCoverageAndWarehouse(unittest.TestCase):
    """Workstream 2: six-dimension coverage, --include-formats, and warehouse format columns."""

    def test_six_dimensions_least_sampled_ranking_and_warehouse_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "eval_warehouse.sqlite"
            # Seed a legacy fact_trials table missing input_format_id / output_format_id
            # to verify additive ALTER TABLE auto-migration.
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE fact_trials (
                    trial_sk INTEGER PRIMARY KEY,
                    event_hash TEXT NOT NULL,
                    run_sk INTEGER NOT NULL,
                    model_sk INTEGER NOT NULL,
                    case_sk INTEGER NOT NULL,
                    trial_index INTEGER NOT NULL,
                    ttft_ms INTEGER,
                    total_latency_ms INTEGER NOT NULL,
                    output_tokens INTEGER NOT NULL,
                    cost_usd REAL NOT NULL,
                    verbosity_ratio REAL NOT NULL,
                    passed INTEGER NOT NULL,
                    verdict_status TEXT NOT NULL,
                    observed_at_utc TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    is_capability_trial INTEGER NOT NULL DEFAULT 1,
                    is_infra_fault INTEGER NOT NULL DEFAULT 0,
                    infra_fault_class TEXT NOT NULL DEFAULT '',
                    excluded_from_capability INTEGER NOT NULL DEFAULT 0,
                    local_load_state TEXT,
                    local_cold_load INTEGER NOT NULL DEFAULT 0,
                    cold_load_overhead_ms INTEGER
                )
                """
            )
            conn.commit()
            conn.close()

            trace_path = tmp_path / "eval_traces.jsonl"
            trace_rows = [
                {
                    "timestamp_utc": f"2026-04-01T00:00:0{i}Z",
                    "step_name": "eval_role_synth_role_a",
                    "drafter_model_id": "synth-slot-a",
                    "upstream_model": "synth-up-a",
                    "role_id": "synth_role_a",
                    "skill_id": "synth-skill-a",
                    "tool_id": "synth_tool_a",
                    "input_format_id": "synth_in_a",
                    "output_format_id": "synth_out_a",
                    "status": "ok",
                    "agreement_status": "agreed",
                    "reward_signal": 1.0,
                    "latency_ms": 200,
                }
                for i in range(4)
            ]
            trace_path.write_text(
                "\n".join(json.dumps(r) for r in trace_rows) + "\n", encoding="utf-8"
            )
            proj_summary = project_eval_analytics(
                trajectory_input=trace_path,
                analytics_db=db_path,
            )
            self.assertFalse(proj_summary["catalogs_mutated"])
            self.assertEqual(proj_summary["rows_ingested"], 4)

            wh_conn = connect_warehouse(db_path)
            try:
                apply_schema(wh_conn)
                cols = {row[1] for row in wh_conn.fetchall("PRAGMA table_info(fact_trials)")}
                self.assertIn("input_format_id", cols)
                self.assertIn("output_format_id", cols)
                row = wh_conn.fetchone(
                    "SELECT input_format_id, output_format_id FROM fact_trials LIMIT 1"
                )
                self.assertEqual(row, ("synth_in_a", "synth_out_a"))
            finally:
                wh_conn.close()

            snap = load_eval_coverage(analytics_db_path=db_path)
            self.assertFalse(snap.catalogs_mutated)
            self.assertEqual(snap.model_sample_count("synth-slot-a", "synth-up-a"), 4)
            self.assertEqual(snap.dimension_sample_count("roles", "synth_role_a"), 4)
            self.assertEqual(snap.dimension_sample_count("skills", "synth-skill-a"), 4)
            self.assertEqual(snap.dimension_sample_count("tools", "synth_tool_a"), 4)
            self.assertEqual(snap.dimension_sample_count("input_formats", "synth_in_a"), 4)
            self.assertEqual(snap.dimension_sample_count("output_formats", "synth_out_a"), 4)

            cases = build_eval_cases(
                include_roles=True,
                include_skills=True,
                include_formats=True,
                roles_catalog={
                    "roles": [
                        {"role_id": "synth_role_a", "role_name": "A"},
                        {"role_id": "synth_role_z", "role_name": "Z"},
                    ]
                },
                skills_catalog={
                    "skills": [
                        {"skill_id": "synth-skill-a", "is_core": False, "status": "active"},
                        {"skill_id": "synth-skill-z", "is_core": False, "status": "active"},
                    ]
                },
                input_formats_catalog={
                    "input_formats": [
                        {"format_id": "synth_in_a", "name": "In A", "description": "A"},
                        {"format_id": "synth_in_z", "name": "In Z", "description": "Z"},
                    ]
                },
                output_formats_catalog={
                    "output_formats": [
                        {"format_id": "synth_out_a", "name": "Out A", "description": "A"},
                        {"format_id": "synth_out_z", "name": "Out Z", "description": "Z"},
                    ]
                },
                tools_catalog={
                    "tools": [
                        {"tool_id": "synth_tool_a", "description": "Tool A"},
                        {"tool_id": "synth_tool_z", "description": "Tool Z"},
                    ]
                },
                coverage=snap,
                targeting_mode="coverage",
                max_cases=6,
            )
            chosen_ids = {
                c["case_id"] for c in cases if c["case_id"] != "baseline_structured_handoff"
            }
            # Every 0-sample 'z' dimension item ranks ahead of 4-sample 'a' items.
            self.assertEqual(
                chosen_ids,
                {
                    "role:synth_role_z",
                    "skill:synth-skill-z",
                    "input_format:synth_in_z",
                    "output_format:synth_out_z",
                    "tool:synth_tool_z",
                },
            )


class TestUnifiedVramCheckerAndWallClockSlicing(unittest.TestCase):
    """Workstream 3: unified data-driven checker scoring and dynamic wall-clock partitioning."""

    def test_vram_aware_checker_scoring_has_zero_static_cloud_or_local_bias(self) -> None:
        ps_payload = {
            "models": [
                {
                    "name": "synth-local-drafter:latest",
                    "size": 8_000_000_000,
                    "size_vram": 8_000_000_000,
                },
                {
                    "name": "synth-local-co:latest",
                    "size": 4_000_000_000,
                    "size_vram": 4_000_000_000,
                },
            ]
        }
        vram_entries = parse_ollama_ps_entries(json.dumps(ps_payload))
        assert vram_entries is not None
        self.assertEqual(len(vram_entries), 2)
        self.assertEqual(vram_entries[1]["size_vram"], 4_000_000_000)

        models_by_id = {
            "synth-local-drafter": {
                "model_id": "synth-local-drafter",
                "provider": "synth-local-host",
                "endpoint_url": "http://127.0.0.1:11434/v1",
                "upstream_model": "synth-local-drafter:latest",
                "status": "active",
            },
            "synth-local-co": {
                "model_id": "synth-local-co",
                "provider": "synth-local-host",
                "endpoint_url": "http://127.0.0.1:11434/v1",
                "upstream_model": "synth-local-co:latest",
                "status": "active",
            },
            "synth-local-cold": {
                "model_id": "synth-local-cold",
                "provider": "synth-local-host",
                "endpoint_url": "http://127.0.0.1:11434/v1",
                "upstream_model": "synth-local-cold:latest",
                "status": "active",
            },
            "synth-cloud-slow": {
                "model_id": "synth-cloud-slow",
                "provider": "synth-cloud-a",
                "endpoint_url": "https://cloud-a.invalid/v1",
                "upstream_model": "synth-cloud-m",
                "status": "active",
            },
        }
        feedback = {
            "slot_outcomes": {
                "synth-local-drafter": {
                    "sample_count": 10,
                    "pass_rate": 0.9,
                    "verdict_compliance_rate": 0.95,
                    "warm_p50_ms": 1200,
                    "cold_load_overhead_ms": 25000,
                    "cost_per_verified_success_usd": 0.0,
                },
                "synth-local-co": {
                    "sample_count": 10,
                    "pass_rate": 0.95,
                    "verdict_compliance_rate": 0.98,
                    "warm_p50_ms": 600,
                    "cold_load_overhead_ms": 12000,
                    "cost_per_verified_success_usd": 0.0,
                },
                "synth-local-cold": {
                    "sample_count": 10,
                    "pass_rate": 0.95,
                    "verdict_compliance_rate": 0.98,
                    "warm_p50_ms": 600,
                    "cold_load_overhead_ms": 25000,
                    "cost_per_verified_success_usd": 0.0,
                },
                "synth-cloud-slow": {
                    "sample_count": 10,
                    "pass_rate": 0.92,
                    "verdict_compliance_rate": 0.95,
                    "warm_p50_ms": 2400,
                    "cost_per_verified_success_usd": 0.03,
                },
            }
        }
        # Scenario A: co-resident local checker has 0ms eviction penalty and beats paid cloud.
        ranked_co = rank_checker_candidates(
            "synth-local-drafter",
            ["synth-cloud-slow", "synth-local-co"],
            models_by_id,
            loaded_local_models={"synth-local-drafter:latest", "synth-local-co:latest"},
            vram_entries=vram_entries,
            vram_capacity_bytes=24_000_000_000,
            feedback=feedback,
        )
        self.assertEqual(ranked_co[0]["slot_id"], "synth-local-co")
        self.assertEqual(ranked_co[0]["vram_eviction_penalty_ms"], 0.0)

        # Scenario B: cold local checker on same GPU incurs eviction penalty and loses to cloud.
        evict_pen = estimate_vram_eviction_penalty_ms(
            drafter_slot_id="synth-local-drafter",
            candidate_slot_id="synth-local-cold",
            drafter_endpoint="http://127.0.0.1:11434/v1",
            candidate_endpoint="http://127.0.0.1:11434/v1",
            drafter_upstream="synth-local-drafter:latest",
            candidate_upstream="synth-local-cold:latest",
            loaded_local_models={"synth-local-drafter:latest"},
            slot_map=feedback["slot_outcomes"],
        )
        self.assertGreater(evict_pen, 20000.0)
        ranked_cold = rank_checker_candidates(
            "synth-local-drafter",
            ["synth-local-cold", "synth-cloud-slow"],
            models_by_id,
            loaded_local_models={"synth-local-drafter:latest"},
            feedback=feedback,
        )
        self.assertEqual(ranked_cold[0]["slot_id"], "synth-cloud-slow")
        self.assertEqual(ranked_cold[0]["vram_eviction_penalty_ms"], 0.0)

        # Reviewer routing respects live loaded_local_models VRAM penalty as well.
        reviewers = select_cross_provider_reviewers(
            drafter_slot_id="synth-local-drafter",
            models_catalog={"models": list(models_by_id.values())},
            feedback=feedback,
            loaded_local_models={"synth-local-drafter:latest"},
            require_distinct_provider=False,
            require_distinct_pool=False,
            count=1,
        )
        self.assertEqual(reviewers[0]["slot_id"], "synth-cloud-slow")

    def test_dynamic_wall_clock_budget_partitioning_gives_all_untested_tags_runs(self) -> None:
        jobs: list[dict[str, Any]] = []
        tags = ["synth-tag-a", "synth-tag-b", "synth-tag-c"]
        for tag in tags:
            for idx in range(10):
                jobs.append(
                    {
                        "slot_id": "synth-local",
                        "display_slot_id": f"synth-local[{tag}]",
                        "upstream_model_override": tag,
                        "checker_slot_id": "synth-cloud-c",
                        "pass_index": 1,
                        "case": {"case_id": f"role:r_{idx}", "role_id": f"r_{idx}"},
                    }
                )
        feedback = {
            "slot_outcomes": {
                "synth-local": {"warm_p50_ms": 5000, "cold_load_overhead_ms": 20000},
            }
        }
        # Budget 120s with 3 tags: tag-a is warm (0s load), b & c need 20s load each -> 40s load.
        # Reserved 1 case each = 40s + 15s = 55s; surplus 65s => ~21.6s/tag => +4 cases/tag.
        sliced = partition_local_wall_clock_budget(
            jobs,
            remaining_wall_clock_ms=120_000,
            local_slots={"synth-local"},
            preloaded_models={"synth-tag-a"},
            feedback=feedback,
        )
        counts: dict[str, int] = {}
        for job in sliced:
            t = str(job["upstream_model_override"])
            counts[t] = counts.get(t, 0) + 1
        self.assertEqual(set(counts.keys()), set(tags))
        for tag in tags:
            self.assertGreaterEqual(counts[tag], 2)
            self.assertLess(counts[tag], 10)

        # Paired reviewer canaries stay together as an atomic unit (>= 2 jobs per tag).
        canary_jobs: list[dict[str, Any]] = []
        for tag in ("synth-tag-x", "synth-tag-y"):
            for variant in ("clean", "flawed"):
                canary_jobs.append(
                    {
                        "slot_id": "synth-local",
                        "upstream_model_override": tag,
                        "checker_slot_id": "synth-local",
                        "pass_index": 1,
                        "case": {
                            "case_id": f"canary:{variant}",
                            "kind": "reviewer_canary",
                            "canary_base_id": "canary-pair-1",
                        },
                    }
                )
        sliced_canaries = partition_local_wall_clock_budget(
            canary_jobs,
            remaining_wall_clock_ms=10_000,
            local_slots={"synth-local"},
            feedback=feedback,
        )
        self.assertEqual(len(sliced_canaries), 4)


class TestMultiWindowQuotaAndStaleHeadroomExpiry(unittest.TestCase):
    """Workstream 4: multi-window quota pacing, zero preemptive choking, and stale expiry."""

    def test_zero_preemptive_tier_choking_on_healthy_free_or_daily_pools(self) -> None:
        models_catalog = {
            "models": [
                {
                    "model_id": "synth-free-open",
                    "provider": "synth-prov-free",
                    "endpoint_url": "https://free.invalid/v1",
                    "quota_pool_key": "synth-prov-free:open",
                    "monthly_budget_usd": 0.0,
                    "rpm_limit": 120,
                    "quota_policy": {"daily_request_limit": 500},
                },
                {
                    "model_id": "synth-unlimited",
                    "provider": "synth-prov-unlim",
                    "endpoint_url": "https://unlim.invalid/v1",
                    "quota_pool_key": "synth-prov-unlim:open",
                    "monthly_budget_usd": 0.0,
                    "quota_windows": [],
                },
            ]
        }
        constrained = constrained_pool_keys_from_catalog(
            models_catalog,
            policy=_synth_policy(),
        )
        # Healthy pools with high RPM or unlimited windows are not choked to concurrency=1.
        self.assertNotIn("synth-prov-free:open", constrained)
        self.assertNotIn("synth-prov-unlim:open", constrained)
        self.assertGreater(
            dynamic_slot_pool_concurrency(models_catalog["models"][0], policy=_synth_policy()), 1
        )
        self.assertGreater(
            dynamic_slot_pool_concurrency(models_catalog["models"][1], policy=_synth_policy()), 1
        )

        # Open headroom incurs zero trickle spacing even when daily_request_limit <= 1000.
        open_delay = compute_trickle_interval_seconds(
            _synth_policy(),
            daily_request_limit=500,
            observation={
                "remaining_requests": 450,
                "limit_requests": 500,
                "reset_value": 60,
            },
            has_pressure=False,
            now=1000.0,
        )
        self.assertEqual(open_delay, 0.0)

        # Low headroom smoothly triggers bounded trickle spacing.
        low_delay = compute_trickle_interval_seconds(
            _synth_policy(),
            daily_request_limit=500,
            observation={
                "remaining_requests": 5,
                "limit_requests": 500,
                "reset_value": 30,
            },
            has_pressure=False,
            now=1000.0,
        )
        self.assertEqual(low_delay, 6.0)

    def test_multi_window_normalization_pacing_and_stale_headroom_expiry(self) -> None:
        specs = normalize_quota_windows(
            [
                {"window_seconds": 60, "request_limit": 30},
                {"window_seconds": 18000, "request_limit": 500, "token_limit": 100000},
                {"window_seconds": 86400, "request_limit": 2000},
            ]
        )
        self.assertEqual([s.window_seconds for s in specs], [60, 18000, 86400])
        self.assertEqual(normalize_quota_windows([]), ())
        legacy = normalize_quota_windows(rpm_limit=40, tpm_limit=50000, daily_request_limit=1000)
        self.assertEqual(
            [(s.window_seconds, s.request_limit) for s in legacy], [(60, 40), (86400, 1000)]
        )

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "quota_state.json"
            clock = [1000.0]
            sleeps: list[float] = []
            gov = QuotaGovernor(
                _synth_policy(),
                state_path=state_path,
                clock=lambda: clock[0],
                sleeper=sleeps.append,
            )
            windows = [{"window_seconds": 18000, "request_limit": 10}]
            # Record a low-headroom header response that resets in 60s (at t=1060).
            gov.record_success(
                "synth-bucket",
                {
                    "remaining_requests": 1,
                    "limit_requests": 10,
                    "reset_value": 60,
                    "quota_source": "provider_header",
                },
                rpm_limit=None,
                tpm_limit=None,
                quota_windows=windows,
                pool_key="synth-pool",
            )
            snap_fresh = gov.status()
            self.assertEqual(snap_fresh["buckets"][0]["remaining_requests"], 1)
            self.assertGreater(snap_fresh["buckets"][0]["min_interval_seconds"], 0.0)

            # Advance past headroom_reset_at (t=1100) and reload from persisted JSON:
            # stale remaining_requests must be cleared so fresh calls are never throttled.
            clock[0] = 1100.0
            gov_reloaded = QuotaGovernor(
                _synth_policy(),
                state_path=state_path,
                clock=lambda: clock[0],
                sleeper=sleeps.append,
            )
            snap_expired = gov_reloaded.status()
            self.assertIsNone(snap_expired["buckets"][0]["remaining_requests"])
            self.assertEqual(snap_expired["buckets"][0]["min_interval_seconds"], 0.0)

        # Direct helper verification for stale persisted headroom expiry.
        stale_row = {
            "remaining_requests": 0,
            "remaining_tokens": 0,
            "headroom_observed_at": 100.0,
            "headroom_reset_at": 160.0,
        }
        self.assertFalse(is_persisted_headroom_fresh(stale_row, now=200.0))
        self.assertTrue(is_persisted_headroom_fresh(stale_row, now=130.0))
        stale_bucket = BucketState(
            concurrency=2,
            remaining_requests=0,
            remaining_tokens=0,
            headroom_observed_at=100.0,
            headroom_reset_at=160.0,
            min_interval_seconds=12.0,
        )
        self.assertTrue(expire_stale_headroom_fields(stale_bucket, now=200.0))
        self.assertIsNone(stale_bucket.remaining_requests)
        self.assertIsNone(stale_bucket.remaining_tokens)
        self.assertEqual(stale_bucket.min_interval_seconds, 0.0)


class TestProductionVramRoutingAndSkillLift(unittest.TestCase):
    """Workstream 5: warm/cold VRAM-aware routing and empirical skill-lift eligibility."""

    def test_vram_aware_effective_latency_batch_amortization_and_skill_recommendations(
        self,
    ) -> None:
        runs = [
            {
                "slot_id": "synth-local-fast",
                "base_slot_id": "synth-local-fast",
                "upstream_model": "synth-fast:latest",
                "case_id": "role:planner",
                "status": "ok",
                "agreement_status": "agreed",
                "verdict_valid": True,
                "infra_fault": False,
                "latency_ms": 18000,
                "local_load_state": "cold_load",
                "local_cold_load": True,
                "cold_load_overhead_ms": 17000,
                "input_tokens": 100,
                "output_tokens": 50,
                "reward_signal": 1.0,
                "estimated_cost_usd": 0.0,
            },
            {
                "slot_id": "synth-local-fast",
                "base_slot_id": "synth-local-fast",
                "upstream_model": "synth-fast:latest",
                "case_id": "role:planner",
                "status": "ok",
                "agreement_status": "agreed",
                "verdict_valid": True,
                "infra_fault": False,
                "latency_ms": 1000,
                "local_load_state": "preloaded_warm",
                "local_cold_load": False,
                "input_tokens": 100,
                "output_tokens": 50,
                "reward_signal": 1.0,
                "estimated_cost_usd": 0.0,
            },
        ]
        digest = summarize_sweep_results(runs)
        fb_snap = build_routing_feedback_snapshot(digest)
        slot_rows = fb_snap["slot_outcomes"]
        self.assertEqual(slot_rows["synth-local-fast"]["warm_p50_ms"], 1000.0)
        self.assertEqual(slot_rows["synth-local-fast"]["cold_load_p50_ms"], 18000.0)
        self.assertEqual(slot_rows["synth-local-fast"]["cold_load_overhead_ms"], 17000.0)

        models = [
            {
                "model_id": "synth-warm-res",
                "provider": "synth-local",
                "endpoint_url": "http://127.0.0.1:11434/v1",
                "upstream_model": "synth-warm:latest",
            },
            {
                "model_id": "synth-cold-spec",
                "provider": "synth-local",
                "endpoint_url": "http://127.0.0.1:11434/v1",
                "upstream_model": "synth-spec:latest",
            },
        ]
        feedback: dict[str, Any] = {
            "generated_at_epoch": 1_900_000_000.0,
            "slot_outcomes": {
                "synth-warm-res": {
                    "sample_count": 10,
                    "pass_rate": 0.85,
                    "verdict_compliance_rate": 0.90,
                    "warm_p50_ms": 800.0,
                    "cold_load_overhead_ms": 20000.0,
                },
                "synth-cold-spec": {
                    "sample_count": 10,
                    "pass_rate": 0.92,
                    "verdict_compliance_rate": 0.95,
                    "warm_p50_ms": 1000.0,
                    "cold_load_overhead_ms": 30000.0,
                },
            },
            "skill_lift_profiles": [
                {
                    "slot_id": "synth-cold-spec",
                    "skill_id": "synth-good-skill",
                    "binding_status": "recommended_with_skills",
                    "skill_lift_delta": 0.25,
                    "skill_assisted_false_positive_rate": 0.05,
                },
                {
                    "slot_id": "synth-cold-spec",
                    "skill_id": "synth-regressed-skill",
                    "binding_status": "needs_skill_calibration",
                    "skill_lift_delta": -0.15,
                    "skill_assisted_false_positive_rate": 0.0,
                },
                {
                    "slot_id": "synth-cold-spec",
                    "skill_id": "synth-noisy-skill",
                    "binding_status": "recommended_with_skills",
                    "skill_lift_delta": 0.20,
                    "skill_assisted_false_positive_rate": 0.45,
                },
            ],
        }
        # Single-item batch: cold specialist pays full 30s swap, so resident warm model wins.
        eff_cold_1 = effective_expected_latency_ms(
            "synth-cold-spec",
            feedback["slot_outcomes"]["synth-cold-spec"],
            model_entry=models[1],
            loaded_local_models={"synth-warm:latest"},
            expected_batch_size=1,
        )
        eff_cold_20 = effective_expected_latency_ms(
            "synth-cold-spec",
            feedback["slot_outcomes"]["synth-cold-spec"],
            model_entry=models[1],
            loaded_local_models={"synth-warm:latest"},
            expected_batch_size=20,
        )
        self.assertEqual(eff_cold_1, 31000.0)
        self.assertEqual(eff_cold_20, 2500.0)

        ranked_b1 = rank_candidates_with_feedback(
            ["synth-warm-res", "synth-cold-spec"],
            feedback,
            models=models,
            loaded_local_models={"synth-warm:latest"},
            expected_batch_size=1,
            now=1_900_000_010.0,
        )
        self.assertEqual(ranked_b1[0], "synth-warm-res")

        # Large batch amortizes cold swap so higher-quality specialist wins.
        ranked_b40 = rank_candidates_with_feedback(
            ["synth-warm-res", "synth-cold-spec"],
            feedback,
            models=models,
            loaded_local_models={"synth-warm:latest"},
            expected_batch_size=40,
            now=1_900_000_010.0,
        )
        self.assertEqual(ranked_b40[0], "synth-cold-spec")

        # Recommended skills include positive-lift healthy-FP skills and skip regressions/high FP.
        skills = recommended_skills_for_slot("synth-cold-spec", feedback)
        self.assertEqual(skills, ["synth-good-skill"])


class TestExpandedUncatalogedPolicyCapGate(unittest.TestCase):
    """Workstream 6: expanded AST gate flags uncataloged splits, ratios, thresholds, priorities."""

    def test_gate_flags_static_policy_literals_and_allows_auto_and_safety_invariants(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapters_dir = root / "adapters"
            adapters_dir.mkdir(parents=True)
            bad_file = adapters_dir / "synth_bad.py"
            bad_file.write_text(
                "\n".join(
                    [
                        'DEFAULT_EXPLORE_SPLIT = "80/15/5"',
                        "STATIC_DISCOVERY_RATIO = 0.25",
                        "HARD_ERROR_THRESHOLD = 3",
                        "STATIC_CASE_LIMIT = 5",
                        'CHECKER_ROUTING_PRIORITY = "cloud_first"',
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            good_file = adapters_dir / "synth_good.py"
            good_file.write_text(
                "\n".join(
                    [
                        'DEFAULT_EXPLORE_SPLIT = "auto"',
                        "# safety-invariant: fail-closed dedup guard",
                        "DEDUP_THRESHOLD = 0.9",
                        "DYNAMIC_LIMIT = load_limit()",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            findings = uncataloged_policy_cap_check([bad_file, good_file], base_dir=root)
            joined = "\n".join(findings)
            self.assertEqual(len(findings), 5)
            for name in (
                "DEFAULT_EXPLORE_SPLIT",
                "STATIC_DISCOVERY_RATIO",
                "HARD_ERROR_THRESHOLD",
                "STATIC_CASE_LIMIT",
                "CHECKER_ROUTING_PRIORITY",
            ):
                self.assertIn(name, joined)
            self.assertNotIn("synth_good.py", joined)


if __name__ == "__main__":
    unittest.main()
