"""Synthetic tests for compute-cloud bench hygiene and bounded branching sub-loops."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.eval_parts.benchmarks.golden_trajectories import evaluate_golden_trajectory_suite
from adapters.pipeline_parts.branching import (
    route_bounded_branch_slices,
    run_routed_bounded_branching,
)
from adapters.quota_parts.admission import TelemetryAdmissionController
from adapters.quota_parts.compute_cloud_bench import (
    build_provider_model_bench,
    format_compute_cloud_bench,
)
from adapters.quota_parts.compute_cloud_headroom import cooling_seconds, slot_headroom_ratio
from adapters.quota_parts.compute_cloud_signals import warehouse_signals

from mprovenAI.harness.gates import negative_framing_detector
from mprovenAI.harness.loop.branch_merge import (
    merge_branch_deltas,
    run_bounded_branching_subloops,
)
from mprovenAI.harness.loop.branching import (
    decompose_plan_into_subloops,
    load_bounded_branching_policy,
)
from mprovenAI.harness.runtime_policy import select_next_roadmap_slice


def _slot(slot_id: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "model_id": slot_id,
        "provider": "synth-prov-alpha",
        "endpoint_url": "https://synth-alpha.invalid/v1",
        "upstream_model": "synth-org/synth-alpha-7b",
        "secret_ref": "secret://local_env/workspace/synth_key_a",
        "privacy_tier": "cloud_zero_retention",
        "rpm_limit": 30,
        "status": "active",
        "quota_pool_key": f"synth-pool-{slot_id}",
    }
    base.update(overrides)
    return base


def _policy():
    policy = load_bounded_branching_policy()
    assert policy is not None
    return policy


class TestBoundedBranchingSubloopsAndBenchHygiene(unittest.TestCase):
    """Cover bench hygiene fixes and catalog-capped bounded branching."""

    def test_planned_slots_stay_out_of_ready_pools(self) -> None:
        planned = _slot(
            "synth-slot-planned",
            provider="synth-prov-planned",
            status="planned",
            endpoint_url="https://synth-planned.invalid/v1",
        )
        active = _slot("synth-slot-active")
        bench = build_provider_model_bench(
            models_catalog={"models": [planned, active]},
            feedback={
                "slot_outcomes": {"synth-slot-active": {"pass_rate": 0.9, "sample_count": 4}}
            },
            quota_state={"pools": []},
            provider_cache_path=Path("ledger/absent_synth_provider_cache.json"),
            warehouse_path=Path("ledger/absent_synth_warehouse.sqlite"),
            ready_local_slots=[],
            ready_cloud_slots=["synth-slot-active"],
        )
        self.assertNotIn("synth-prov-planned", bench["providers"])
        self.assertIn("synth-prov-alpha", bench["providers"])
        self.assertEqual(bench["ready_pools"], ["synth-prov-alpha"])
        self.assertFalse(bench["catalogs_mutated"])

    def test_verified_first_ranking_and_honest_unverified_labels(self) -> None:
        verified = _slot("synth-slot-verified", upstream_model="synth-org/synth-verified-7b")
        unverified = _slot(
            "synth-slot-fresh",
            upstream_model="synth-org/synth-fresh-7b",
            quota_pool_key="synth-pool-fresh",
        )
        bench = build_provider_model_bench(
            models_catalog={"models": [unverified, verified]},
            feedback={
                "slot_outcomes": {
                    "synth-slot-verified": {"pass_rate": 0.91, "sample_count": 6},
                    "synth-slot-fresh": {"pass_rate": 0.99, "sample_count": 0},
                }
            },
            quota_state={"pools": []},
            provider_cache_path=Path("ledger/absent_synth_provider_cache.json"),
            warehouse_path=Path("ledger/absent_synth_warehouse.sqlite"),
        )
        rows = bench["providers"]["synth-prov-alpha"]
        self.assertEqual(rows[0]["slot_id"], "synth-slot-verified")
        self.assertEqual(rows[1]["slot_id"], "synth-slot-fresh")
        prose = format_compute_cloud_bench(bench)
        self.assertIn("top verified synth-slot-verified (91% n=6)", prose)
        self.assertNotIn("top verified synth-slot-fresh", prose)
        self.assertEqual(negative_framing_detector(prose), [])

        discovered_only = build_provider_model_bench(
            models_catalog={"models": [_slot("synth-slot-host")]},
            feedback={"slot_outcomes": {}},
            quota_state={"pools": []},
            provider_cache_path=Path("ledger/absent_synth_provider_cache.json"),
            warehouse_path=Path("ledger/absent_synth_warehouse.sqlite"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "provider_models_cache.json"
            cache_path.write_text(
                json.dumps(
                    {
                        "providers": {
                            "synth-prov-alpha|https://synth-alpha.invalid/v1": {
                                "provider": "synth-prov-alpha",
                                "endpoint_url": "https://synth-alpha.invalid/v1",
                                "reachable": True,
                                "discovered_models": ["synth-org/synth-preview-chat"],
                                "discovered_model_metadata": {
                                    "synth-org/synth-preview-chat": {"type": "chat"}
                                },
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            mixed = build_provider_model_bench(
                models_catalog={
                    "models": [_slot("synth-slot-host", status="active", upstream_model="")]
                },
                feedback={"slot_outcomes": {}},
                quota_state={"pools": []},
                provider_cache_path=cache_path,
                warehouse_path=Path("ledger/absent_synth_warehouse.sqlite"),
            )
        labels = format_compute_cloud_bench(mixed)
        self.assertTrue(
            "top discovered" in labels or "top active synth-slot-host (unverified)" in labels
        )
        self.assertNotIn("top verified synth-org/synth-preview-chat", labels)
        _ = discovered_only

    def test_metadata_driven_embedding_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "provider_models_cache.json"
            cache_path.write_text(
                json.dumps(
                    {
                        "providers": {
                            "synth-prov-alpha|https://synth-alpha.invalid/v1": {
                                "provider": "synth-prov-alpha",
                                "endpoint_url": "https://synth-alpha.invalid/v1",
                                "reachable": True,
                                "discovered_models": [
                                    "synth-org/synth-chat-7b",
                                    "synth-org/synth-bge-embed",
                                ],
                                "discovered_model_metadata": {
                                    "synth-org/synth-chat-7b": {"type": "chat"},
                                    "synth-org/synth-bge-embed": {
                                        "type": "embeddings",
                                        "task_name": "text-embeddings",
                                    },
                                },
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            bench = build_provider_model_bench(
                models_catalog={"models": [_slot("synth-slot-host", upstream_model="")]},
                quota_state={"pools": []},
                provider_cache_path=cache_path,
                warehouse_path=Path("ledger/absent_synth_warehouse.sqlite"),
                feedback={"slot_outcomes": {}},
            )
        models = [
            str(row.get("upstream_model") or "") for row in bench["providers"]["synth-prov-alpha"]
        ]
        self.assertIn("synth-org/synth-chat-7b", models)
        self.assertNotIn("synth-org/synth-bge-embed", models)

    def test_persisted_epoch_cooldown_sets_zero_headroom(self) -> None:
        now = 1_900_000_000.0
        row = {"pool_key": "synth-pool-synth-slot-cool", "cooldown_until": now + 45.0}
        self.assertEqual(cooling_seconds(row, now=now), 45.0)
        header_row = {
            "pool_key": "synth-pool-synth-slot-cool",
            "header_reset_until": now + 12.0,
        }
        self.assertEqual(cooling_seconds(header_row, now=now), 12.0)
        slot = _slot("synth-slot-cool")
        headroom = slot_headroom_ratio(
            slot,
            {"synth-pool-synth-slot-cool": row},
            now=now,
        )
        self.assertEqual(headroom, 0.0)
        bench = build_provider_model_bench(
            models_catalog={"models": [slot]},
            quota_state={"pools": [row]},
            feedback={"slot_outcomes": {"synth-slot-cool": {"pass_rate": 0.8, "sample_count": 3}}},
            provider_cache_path=Path("ledger/absent_synth_provider_cache.json"),
            warehouse_path=Path("ledger/absent_synth_warehouse.sqlite"),
            now=now,
        )
        self.assertEqual(bench["providers"]["synth-prov-alpha"][0]["headroom_ratio"], 0.0)
        self.assertEqual(bench["ready_pools"], [])
        prose = format_compute_cloud_bench(bench)
        self.assertIn("cooling", prose)

    def test_true_cross_host_lineage_grouping(self) -> None:
        local = _slot(
            "synth-slot-local",
            provider="synth-prov-local",
            endpoint_url="http://127.0.0.1:11434/v1",
            upstream_model="synth-org/synth-share-7b",
        )
        cloud = _slot(
            "synth-slot-cloud",
            provider="synth-prov-cloud",
            endpoint_url="https://synth-cloud.invalid/v1",
            upstream_model="cloud/synth-share-7b-instruct",
        )
        solo = _slot(
            "synth-slot-solo",
            provider="synth-prov-solo",
            endpoint_url="https://synth-solo.invalid/v1",
            upstream_model="synth-org/synth-solo-3b",
        )
        bench = build_provider_model_bench(
            models_catalog={"models": [local, cloud, solo]},
            feedback={
                "slot_outcomes": {
                    "synth-slot-local": {"pass_rate": 0.8, "sample_count": 2},
                    "synth-slot-cloud": {"pass_rate": 0.8, "sample_count": 2},
                    "synth-slot-solo": {"pass_rate": 0.8, "sample_count": 2},
                }
            },
            quota_state={"pools": []},
            provider_cache_path=Path("ledger/absent_synth_provider_cache.json"),
            warehouse_path=Path("ledger/absent_synth_warehouse.sqlite"),
        )
        lineages = {item["canonical_lineage"] for item in bench["cross_host_lineages"]}
        self.assertTrue(lineages)
        prose = format_compute_cloud_bench(bench)
        self.assertIn("Cross-host failover lineages:", prose)
        self.assertNotIn("Cross-host lineage:", prose)
        solo_block = prose.split("synth-prov-solo:")[1].split("synth-prov-")[0]
        self.assertNotIn("Alternate-host lineages:", solo_block)

    def test_warehouse_sample_counts_feed_verified_rank(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "eval_warehouse.sqlite"
            conn = sqlite3.connect(db_path)
            conn.execute(
                "CREATE VIEW v_model_behavior_dossier AS "
                "SELECT 'synth-slot-ware' AS slot_id, 0.88 AS pass_rate, "
                "400 AS p50_latency_ms, 5 AS trial_count"
            )
            conn.execute(
                "CREATE TABLE fact_trials (model_sk INTEGER, output_tokens INTEGER, passed INTEGER)"
            )
            conn.execute(
                "CREATE TABLE dim_models (model_sk INTEGER, slot_id TEXT, is_current INTEGER)"
            )
            conn.commit()
            conn.close()
            signals = warehouse_signals(db_path)
        self.assertEqual(signals["synth-slot-ware"]["capability_runs"], 5)
        self.assertEqual(signals["synth-slot-ware"]["sample_count"], 5)

    def test_bounded_branching_merge_caps_conflict_and_rollback(self) -> None:
        policy = _policy()
        ledger = {"phase": "BRANCH", "artifacts": []}
        plan = {
            "parent_goal_id": "synth-goal-branch",
            "spawn_reason": "decompose_plan",
            "slices": [
                {
                    "slice_id": "synth-slice-a",
                    "spawn_reason": "edit_slice_a",
                    "target_files": ["synth/a.txt"],
                },
                {
                    "slice_id": "synth-slice-b",
                    "spawn_reason": "edit_slice_b",
                    "target_files": ["synth/b.txt"],
                },
            ],
        }
        records, err = decompose_plan_into_subloops(plan, policy)
        self.assertIsNone(err)
        self.assertEqual(records[0]["parent_goal_id"], "synth-goal-branch")
        self.assertEqual(records[0]["spawn_reason"], "edit_slice_a")

        def _ok(record: Mapping[str, Any], _projected: Mapping[str, Any]) -> dict[str, Any]:
            path = record["target_files"][0]
            return {"status": "verified", "delta": {"files": {path: "ok"}, "ledger": {}}}

        advanced = run_bounded_branching_subloops(
            plan, ledger=ledger, branch_runner=_ok, policy=policy
        )
        self.assertEqual(advanced["final_state"], "ADVANCED")
        self.assertEqual(advanced["merged_delta"]["files"]["synth/a.txt"], "ok")
        self.assertFalse(advanced["catalogs_mutated"])

        wide = {
            "parent_goal_id": "synth-goal-wide",
            "slices": [
                {"slice_id": f"synth-slice-{idx}", "target_files": [f"synth/{idx}.txt"]}
                for idx in range(policy.max_branches_per_node + 1)
            ],
        }
        capped = run_bounded_branching_subloops(
            wide, ledger=ledger, branch_runner=_ok, policy=policy
        )
        self.assertEqual(capped["final_state"], "BLOCKED")
        self.assertTrue(capped["rolled_back"])
        self.assertEqual(capped["ledger"], ledger)

        deep = {
            "parent_goal_id": "synth-goal-deep",
            "slices": [
                {
                    "slice_id": "synth-slice-mid",
                    "slices": [
                        {
                            "slice_id": "synth-slice-leaf",
                            "slices": [{"slice_id": "synth-slice-too-deep"}],
                        }
                    ],
                }
            ],
        }
        depth_hit = run_bounded_branching_subloops(
            deep, ledger=ledger, branch_runner=_ok, policy=policy
        )
        self.assertEqual(depth_hit["reason"], "max_spawn_depth")

        def _conflict(record: Mapping[str, Any], _projected: Mapping[str, Any]) -> dict[str, Any]:
            return {
                "status": "verified",
                "delta": {"files": {"synth/shared.txt": record["slice_id"]}, "ledger": {}},
            }

        conflicted = run_bounded_branching_subloops(
            plan, ledger=ledger, branch_runner=_conflict, policy=policy
        )
        self.assertEqual(conflicted["reason"], "conflicting_delta")
        self.assertEqual(conflicted["ledger"]["phase"], "BRANCH")

        def _fail(record: Mapping[str, Any], projected: Mapping[str, Any]) -> dict[str, Any]:
            if record["slice_id"] == "synth-slice-b":
                return {"status": "failed"}
            return _ok(record, projected)

        rolled = run_bounded_branching_subloops(
            plan, ledger=ledger, branch_runner=_fail, policy=policy
        )
        self.assertEqual(rolled["reason"], "branch_verification_failed")
        self.assertEqual(rolled["ledger"], ledger)

        merged, conflicts = merge_branch_deltas(
            [
                {"delta": {"files": {"synth/a.txt": "one"}, "ledger": {}}},
                {"delta": {"files": {"synth/a.txt": "two"}, "ledger": {}}},
            ],
            policy,
        )
        self.assertTrue(conflicts)
        self.assertEqual(merged["merge_policy"], "fail_closed_on_conflict")

        budgeted = run_bounded_branching_subloops(
            plan, ledger=ledger, branch_runner=_ok, policy=policy, cycle_budget=1
        )
        self.assertEqual(budgeted["reason"], "cycle_budget")

    def test_per_slice_headroom_routing_spreads_providers(self) -> None:
        alpha = _slot("synth-slot-alpha")
        beta = _slot(
            "synth-slot-beta",
            provider="synth-prov-beta",
            endpoint_url="https://synth-beta.invalid/v1",
            upstream_model="synth-org/synth-beta-7b",
            quota_pool_key="synth-pool-beta",
        )
        slices = [
            {"slice_id": "synth-slice-a", "parent_goal_id": "synth-goal", "spawn_reason": "a"},
            {"slice_id": "synth-slice-b", "parent_goal_id": "synth-goal", "spawn_reason": "b"},
        ]
        routes = route_bounded_branch_slices(
            slices,
            models_catalog={"models": [alpha, beta]},
            ready_slot_ids=["synth-slot-alpha", "synth-slot-beta"],
            admission=TelemetryAdmissionController(),
            feedback={
                "slot_outcomes": {
                    "synth-slot-alpha": {"pass_rate": 0.9, "sample_count": 4},
                    "synth-slot-beta": {"pass_rate": 0.89, "sample_count": 4},
                }
            },
            quota_state={
                "pools": [
                    {
                        "pool_key": "synth-pool-synth-slot-alpha",
                        "remaining_requests": 20,
                        "limit_requests": 30,
                    },
                    {
                        "pool_key": "synth-pool-beta",
                        "remaining_requests": 20,
                        "limit_requests": 30,
                    },
                ]
            },
            harnesses_catalog=json.loads(
                Path("catalogs/harnesses.json").read_text(encoding="utf-8")
            ),
        )
        providers = {item["provider"] for item in routes}
        lineages = {item["canonical_lineage"] for item in routes}
        self.assertEqual(len(providers), 2)
        self.assertEqual(len(lineages), 2)

        def _ok(record: Mapping[str, Any], _projected: Mapping[str, Any]) -> dict[str, Any]:
            return {
                "status": "verified",
                "delta": {"files": {f"{record['slice_id']}.txt": "ok"}, "ledger": {}},
            }

        routed = run_routed_bounded_branching(
            {
                "parent_goal_id": "synth-goal",
                "slices": slices,
            },
            ledger={"phase": "BRANCH"},
            models_catalog={"models": [alpha, beta]},
            ready_slot_ids=["synth-slot-alpha", "synth-slot-beta"],
            admission=TelemetryAdmissionController(),
            branch_callback=_ok,
            feedback={
                "slot_outcomes": {
                    "synth-slot-alpha": {"pass_rate": 0.9, "sample_count": 4},
                    "synth-slot-beta": {"pass_rate": 0.89, "sample_count": 4},
                }
            },
            harnesses_catalog=json.loads(
                Path("catalogs/harnesses.json").read_text(encoding="utf-8")
            ),
        )
        self.assertEqual(routed["final_state"], "ADVANCED")
        self.assertFalse(routed["catalogs_mutated"])

    def test_golden_trajectories_and_roadmap_advance_without_catalog_mutation(self) -> None:
        catalogs_before = {
            path: path.read_bytes() for path in Path("catalogs").rglob("*.json") if path.is_file()
        }
        report = evaluate_golden_trajectory_suite(split="all")
        ids = {row["trajectory_id"] for row in report["results"]}
        self.assertIn("bounded_branching_subloops_advanced", ids)
        self.assertIn("bounded_branching_subloops_rollback_blocked", ids)
        self.assertEqual(report["passed_trajectories"], report["total_trajectories"])
        self.assertFalse(report["catalogs_mutated"])
        selection = select_next_roadmap_slice(Path("."))
        self.assertEqual(selection["errors"], [])
        ranked = [item["slice_id"] for item in selection["ranked_slices"]]
        self.assertNotIn("bounded-branching-subloops", ranked)
        deferred = {item["slice_id"] for item in selection["deferred_slices"]}
        self.assertIn("thin-local-ui-and-edge-bridge", deferred)
        self.assertEqual(
            len(
                next(
                    item
                    for item in selection["deferred_slices"]
                    if item["slice_id"] == "thin-local-ui-and-edge-bridge"
                )["activation_triggers"]
            ),
            3,
        )
        for path, payload in catalogs_before.items():
            self.assertEqual(path.read_bytes(), payload)


if __name__ == "__main__":
    unittest.main()
