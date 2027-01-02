"""Synthetic tests for bounded DAG task-graph orchestration across isolated worktrees."""

from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.eval_parts.benchmarks.golden_trajectories import evaluate_golden_trajectory_suite
from adapters.pipeline_parts.task_graph_runner import (
    route_task_graph_wave,
    run_task_graph_in_worktrees,
)
from adapters.pipeline_parts.worktree_bridge import (
    apply_verified_deltas_atomic,
    cleanup_ephemeral_worktree,
    create_ephemeral_worktree,
)
from adapters.quota_parts.admission import TelemetryAdmissionController

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.loop.task_graph import (
    TaskGraphPolicy,
    load_task_graph_policy,
    plan_bounded_task_graph,
)
from mprovenAI.harness.loop.task_graph_exec import run_bounded_task_graph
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


def _policy() -> TaskGraphPolicy:
    pol = load_task_graph_policy()
    assert pol is not None
    return pol


class TestBoundedTaskGraphWorktrees(unittest.TestCase):
    """Cover pure-Python DAG planner/executor, isolated worktrees, routing, and roadmap sync."""

    def test_pure_dag_planner_and_executor_waves_caps_cycles_and_rollback(self) -> None:
        policy = _policy()
        ledger = {"phase": "GRAPH", "artifacts": []}
        diamond = {
            "parent_goal_id": "synth-goal-dag",
            "spawn_reason": "multi_slice_dag",
            "nodes": [
                {
                    "node_id": "synth-a",
                    "depends_on": [],
                    "write_paths": ["synth/a.txt"],
                },
                {
                    "node_id": "synth-b",
                    "depends_on": [],
                    "write_paths": ["synth/b.txt"],
                },
                {
                    "node_id": "synth-c",
                    "depends_on": ["synth-a", "synth-b"],
                    "write_paths": ["synth/c.txt"],
                },
            ],
        }
        waves, err = plan_bounded_task_graph(diamond, policy)
        self.assertIsNone(err)
        self.assertEqual(
            [[n["node_id"] for n in w] for w in waves], [["synth-a", "synth-b"], ["synth-c"]]
        )

        seen_deps: dict[str, Any] = {}

        def _ok(node: Mapping[str, Any], projected: Mapping[str, Any]) -> dict[str, Any]:
            if "dependency_outputs" in projected:
                seen_deps[str(node["node_id"])] = projected["dependency_outputs"]
            path = str(node["write_paths"][0])
            return {
                "status": "verified",
                "delta": {"files": {path: f"ok:{node['node_id']}"}, "ledger": {}},
            }

        advanced = run_bounded_task_graph(diamond, ledger=ledger, node_runner=_ok, policy=policy)
        self.assertEqual(advanced["final_state"], "ADVANCED")
        self.assertEqual(advanced["stages_executed"], ["plan_graph", "execute_waves", "merge"])
        self.assertEqual(set(seen_deps["synth-c"]), {"synth-a", "synth-b"})
        self.assertFalse(advanced["catalogs_mutated"])

        wide_graph = {
            "parent_goal_id": "synth-wide",
            "nodes": [
                {"node_id": f"synth-w{i}", "depends_on": [], "write_paths": [f"synth/w{i}.txt"]}
                for i in range(policy.max_parallel_nodes + 1)
            ],
        }
        chunked_waves, chunk_err = plan_bounded_task_graph(wide_graph, policy)
        self.assertIsNone(chunk_err)
        self.assertLessEqual(max(len(w) for w in chunked_waves), policy.max_parallel_nodes)

        cyclic = {
            "nodes": [
                {"node_id": "synth-1", "depends_on": ["synth-2"], "write_paths": ["synth/1.txt"]},
                {"node_id": "synth-2", "depends_on": ["synth-1"], "write_paths": ["synth/2.txt"]},
            ]
        }
        cyc_res = run_bounded_task_graph(cyclic, ledger=ledger, node_runner=_ok, policy=policy)
        self.assertEqual((cyc_res["final_state"], cyc_res["reason"]), ("BLOCKED", "cycle_detected"))
        self.assertTrue(cyc_res["rolled_back"])

        overlap = {
            "nodes": [
                {"node_id": "synth-1", "depends_on": [], "write_paths": ["synth/shared.txt"]},
                {"node_id": "synth-2", "depends_on": [], "write_paths": ["synth/shared.txt"]},
            ]
        }
        ov_res = run_bounded_task_graph(overlap, ledger=ledger, node_runner=_ok, policy=policy)
        self.assertEqual(
            (ov_res["final_state"], ov_res["reason"]), ("BLOCKED", "overlapping_write_paths")
        )

        too_many = {
            "nodes": [
                {"node_id": f"synth-n{i}", "depends_on": [], "write_paths": [f"synth/n{i}.txt"]}
                for i in range(policy.max_graph_nodes + 1)
            ]
        }
        cap_res = run_bounded_task_graph(too_many, ledger=ledger, node_runner=_ok, policy=policy)
        self.assertEqual(cap_res["reason"], "max_graph_nodes")

        too_deep_nodes = []
        for idx in range(policy.max_graph_depth + 1):
            deps = [] if idx == 0 else [f"synth-d{idx - 1}"]
            too_deep_nodes.append(
                {
                    "node_id": f"synth-d{idx}",
                    "depends_on": deps,
                    "write_paths": [f"synth/d{idx}.txt"],
                }
            )
        depth_res = run_bounded_task_graph(
            {"nodes": too_deep_nodes}, ledger=ledger, node_runner=_ok, policy=policy
        )
        self.assertEqual(depth_res["reason"], "max_graph_depth")

        def _scope_escape(_node: Mapping[str, Any], _proj: Mapping[str, Any]) -> dict[str, Any]:
            return {
                "status": "verified",
                "delta": {"files": {"synth/undeclared.txt": "bad"}, "ledger": {}},
            }

        esc_res = run_bounded_task_graph(
            diamond, ledger=ledger, node_runner=_scope_escape, policy=policy
        )
        self.assertEqual(
            (esc_res["final_state"], esc_res["reason"]), ("BLOCKED", "write_path_scope_violation")
        )
        self.assertEqual(esc_res["ledger"], ledger)

        def _fail_b(node: Mapping[str, Any], proj: Mapping[str, Any]) -> dict[str, Any]:
            if node["node_id"] == "synth-b":
                return {"status": "failed"}
            return _ok(node, proj)

        fail_res = run_bounded_task_graph(
            diamond, ledger=ledger, node_runner=_fail_b, policy=policy
        )
        self.assertEqual(
            (fail_res["final_state"], fail_res["reason"]), ("BLOCKED", "node_verification_failed")
        )
        self.assertEqual(fail_res["ledger"], ledger)

    def test_worktree_bridge_executes_routes_merges_and_cleans_up_unconditionally(self) -> None:
        alpha = _slot("synth-slot-alpha")
        beta = _slot(
            "synth-slot-beta",
            provider="synth-prov-beta",
            endpoint_url="https://synth-beta.invalid/v1",
            upstream_model="synth-org/synth-beta-7b",
            quota_pool_key="synth-pool-beta",
        )
        harnesses = json.loads(Path("catalogs/harnesses.json").read_text(encoding="utf-8"))
        feedback = {
            "slot_outcomes": {
                "synth-slot-alpha": {"pass_rate": 0.91, "sample_count": 4},
                "synth-slot-beta": {"pass_rate": 0.9, "sample_count": 4},
            }
        }
        graph = {
            "parent_goal_id": "synth-goal-wt",
            "nodes": [
                {"node_id": "synth-left", "depends_on": [], "write_paths": ["app/left.txt"]},
                {"node_id": "synth-right", "depends_on": [], "write_paths": ["app/right.txt"]},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            wt_root = Path(tmp) / "worktrees"
            (root / "app").mkdir(parents=True)
            (root / "catalogs").mkdir(parents=True)
            (root / "app" / "base.txt").write_text("base\n", encoding="utf-8")
            (root / "catalogs" / "guard.json").write_text("{}\n", encoding="utf-8")

            seen_paths: list[Path] = []

            def _exec(
                node: Mapping[str, Any],
                worktree_path: Path,
                route: Mapping[str, Any],
                _projected: Mapping[str, Any],
            ) -> dict[str, Any]:
                seen_paths.append(worktree_path)
                rel = str(node["write_paths"][0])
                target = worktree_path / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(f"written-by:{route.get('drafter_slot_id')}\n", encoding="utf-8")
                return {"status": "verified"}

            dry = run_task_graph_in_worktrees(
                graph,
                workspace_root=root,
                ledger={"phase": "WT"},
                models_catalog={"models": [alpha, beta]},
                ready_slot_ids=["synth-slot-alpha", "synth-slot-beta"],
                admission=TelemetryAdmissionController(),
                node_executor=_exec,
                feedback=feedback,
                harnesses_catalog=harnesses,
                dry_run=True,
                temp_root=wt_root,
            )
            self.assertEqual(dry["final_state"], "ADVANCED")
            self.assertFalse(dry["applied"])
            self.assertTrue(dry["worktrees_cleaned"])
            self.assertTrue(dry["approval_required"])
            self.assertFalse(dry["catalogs_mutated"])
            self.assertFalse((root / "app" / "left.txt").exists())

            applied = run_task_graph_in_worktrees(
                graph,
                workspace_root=root,
                ledger={"phase": "WT"},
                models_catalog={"models": [alpha, beta]},
                ready_slot_ids=["synth-slot-alpha", "synth-slot-beta"],
                admission=TelemetryAdmissionController(),
                node_executor=_exec,
                feedback=feedback,
                harnesses_catalog=harnesses,
                dry_run=False,
                temp_root=wt_root,
            )
            self.assertEqual(applied["final_state"], "ADVANCED")
            self.assertTrue(applied["applied"])
            self.assertTrue(applied["worktrees_cleaned"])
            self.assertFalse(applied["catalogs_mutated"])
            self.assertEqual(applied["touched_files"], ["app/left.txt", "app/right.txt"])
            self.assertTrue((root / "app" / "left.txt").is_file())
            self.assertTrue((root / "app" / "right.txt").is_file())
            self.assertEqual(len({r["provider"] for r in applied["node_routes"]}), 2)
            self.assertEqual(len({r["canonical_lineage"] for r in applied["node_routes"]}), 2)
            self.assertEqual(list(wt_root.iterdir()), [])
            self.assertTrue(all(p != root for p in seen_paths))

    def test_worktree_rollback_catalog_protection_and_git_mode(self) -> None:
        alpha = _slot("synth-slot-alpha")
        beta = _slot(
            "synth-slot-beta",
            provider="synth-prov-beta",
            endpoint_url="https://synth-beta.invalid/v1",
            upstream_model="synth-org/synth-beta-7b",
            quota_pool_key="synth-pool-beta",
        )
        harnesses = json.loads(Path("catalogs/harnesses.json").read_text(encoding="utf-8"))
        feedback = {
            "slot_outcomes": {
                "synth-slot-alpha": {"pass_rate": 0.91, "sample_count": 4},
                "synth-slot-beta": {"pass_rate": 0.9, "sample_count": 4},
            }
        }
        graph = {
            "parent_goal_id": "synth-goal-wt",
            "nodes": [
                {"node_id": "synth-left", "depends_on": [], "write_paths": ["app/left.txt"]},
                {"node_id": "synth-right", "depends_on": [], "write_paths": ["app/right.txt"]},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            wt_root = Path(tmp) / "worktrees"
            (root / "app").mkdir(parents=True)
            (root / "catalogs").mkdir(parents=True)
            (root / "catalogs" / "guard.json").write_text("{}\n", encoding="utf-8")

            def _catalog_tamper(
                _node: Mapping[str, Any],
                worktree_path: Path,
                _route: Mapping[str, Any],
                _proj: Mapping[str, Any],
            ) -> dict[str, Any]:
                (worktree_path / "catalogs" / "guard.json").write_text(
                    '{"mutated": true}\n', encoding="utf-8"
                )
                return {"status": "verified"}

            blocked = run_task_graph_in_worktrees(
                graph,
                workspace_root=root,
                ledger={"phase": "WT"},
                models_catalog={"models": [alpha, beta]},
                ready_slot_ids=["synth-slot-alpha", "synth-slot-beta"],
                admission=TelemetryAdmissionController(),
                node_executor=_catalog_tamper,
                feedback=feedback,
                harnesses_catalog=harnesses,
                temp_root=wt_root,
            )
            self.assertEqual(blocked["final_state"], "BLOCKED")
            self.assertTrue(blocked["rolled_back"])
            self.assertTrue(blocked["worktrees_cleaned"])
            self.assertFalse(blocked["catalogs_mutated"])
            self.assertEqual((root / "catalogs" / "guard.json").read_text(encoding="utf-8"), "{}\n")
            self.assertEqual(list(wt_root.iterdir()), [])

            git_calls: list[tuple[str, ...]] = []
            min_git_add_len = 5

            def _fake_git(argv: Sequence[str], _cwd: Path) -> tuple[int, str, str]:
                git_calls.append(tuple(argv))
                if len(argv) >= min_git_add_len and argv[1] == "worktree" and argv[2] == "add":
                    Path(argv[4]).mkdir(parents=True, exist_ok=True)
                return 0, "", ""

            (root / ".git").mkdir(exist_ok=True)
            wt = create_ephemeral_worktree(
                root,
                node_id="synth-git-node",
                mode="git_worktree",
                temp_root=wt_root,
                git_runner=_fake_git,
            )
            self.assertEqual(wt.workspace_mode, "git_worktree")
            self.assertTrue(cleanup_ephemeral_worktree(wt, git_runner=_fake_git))
            self.assertTrue(any("add" in call for call in git_calls))
            self.assertTrue(any("remove" in call for call in git_calls))

            prot = apply_verified_deltas_atomic(root, {"catalogs/guard.json": "{}"}, dry_run=False)
            self.assertFalse(prot["applied"])
            self.assertTrue(prot["violations"])

            wave_routes = route_task_graph_wave(
                [{"node_id": "synth-r1"}, {"node_id": "synth-r2"}],
                models_catalog={"models": [alpha, beta]},
                ready_slot_ids=["synth-slot-alpha", "synth-slot-beta"],
                admission=TelemetryAdmissionController(),
                feedback=feedback,
                harnesses_catalog=harnesses,
            )
            self.assertEqual(len({r["provider"] for r in wave_routes}), 2)

    def test_golden_trajectories_roadmap_archive_backfill_and_deferred_ui(self) -> None:
        catalogs_before = {
            path: path.read_bytes() for path in Path("catalogs").rglob("*.json") if path.is_file()
        }
        report = evaluate_golden_trajectory_suite(split="all")
        ids = {row["trajectory_id"] for row in report["results"]}
        self.assertIn("task_graph_worktrees_advanced", ids)
        self.assertIn("task_graph_worktrees_rollback_blocked", ids)
        self.assertEqual(report["passed_trajectories"], report["total_trajectories"])
        self.assertFalse(report["catalogs_mutated"])

        completed, err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        self.assertIsNone(err)
        assert isinstance(completed, Mapping)
        by_id = {
            str(item["slice_id"]): item
            for item in completed.get("completed_slices", [])
            if isinstance(item, Mapping)
        }
        self.assertEqual(by_id["bounded-branching-subloops"]["merged_commit"], "c0c3c0b")
        self.assertEqual(by_id["orch-bounded-task-graph-worktrees"]["pr_ref"], "#168")
        self.assertEqual(by_id["orch-bounded-task-graph-worktrees"]["merged_commit"], "5419e08")

        selection = select_next_roadmap_slice(Path("."))
        self.assertEqual(selection["errors"], [])
        ranked = [item["slice_id"] for item in selection["ranked_slices"]]
        self.assertNotIn("orch-bounded-task-graph-worktrees", ranked)
        deferred = {item["slice_id"]: item for item in selection["deferred_slices"]}
        self.assertIn("thin-local-ui-and-edge-bridge", deferred)
        self.assertEqual(len(deferred["thin-local-ui-and-edge-bridge"]["activation_triggers"]), 3)
        for path, payload in catalogs_before.items():
            self.assertEqual(path.read_bytes(), payload)


if __name__ == "__main__":
    unittest.main()
