"""Synthetic tests for canary scoring, calibration hygiene, and archive shards."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

from adapters.analytics_parts.calibration_targets import (
    median_latency_ms,
    resolve_latency_budget_ms,
    technical_target_weight,
)
from adapters.analytics_parts.income_reach import shape_income_reach_reward
from adapters.analytics_parts.normalize import normalize_event
from adapters.analytics_parts.outcome_profiles import resolve_active_outcome_profile
from adapters.analytics_parts.project import project_eval_analytics
from adapters.analytics_parts.reward_loop import (
    _group_skill_lift,
    calibrate_income_reach_rewards,
)
from adapters.analytics_parts.trial_class import canary_passed_flag, classify_infra_fault

from mprovenAI.harness.catalog_hygiene import (
    iter_catalog_source_files,
    load_catalog_payload,
    load_roadmap_slices,
)
from mprovenAI.harness.runtime_policy import select_next_roadmap_slice


def _synth_trace(**fields: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "harness_id": "dev",
        "step_name": "synth-eval-step",
        "phase_before": "DRAFT",
        "phase_after": "DONE",
        "status": "committed",
        "reward_signal": 1.0,
        "goal_complexity": "standard",
        "selected_model_id": "synth-slot-a",
        "provider": "synth-cloud-alpha",
        "upstream_model": "synth-upstream-a",
        "timestamp_utc": "2026-12-24T12:00:00Z",
        "latency_ms": 100,
        "ttft_ms": 15,
        "output_tokens": 20,
        "input_tokens": 10,
        "estimated_cost_usd": 0.01,
        "trial_index": 1,
        "passed": True,
        "case_id": "synth-case-1",
        "suite_id": "synth-suite",
        "split": "dev",
    }
    payload.update(fields)
    return payload


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _write_synth_catalogs(root: Path, *, windows: list[dict[str, str]] | None = None) -> Path:
    catalogs = root / "catalogs"
    models_dir = catalogs / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    (models_dir / "01_synth.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "model_id": "synth-slot-a",
                        "provider": "synth-cloud-alpha",
                        "upstream_model": "synth-upstream-a",
                        "rl_prior_weight": 0.5,
                    },
                    {
                        "model_id": "synth-local-slot",
                        "provider": "local_synth",
                        "upstream_model": "synth-local-up",
                        "rl_prior_weight": 0.5,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    (catalogs / "harnesses.json").write_text(
        json.dumps(
            {
                "harnesses": [
                    {
                        "harness_id": "dev",
                        "outcome_calibration_policy": {
                            "mode_label": "Eval Lab",
                            "default_outcome_profile": "off",
                            "allow_outcome_profiles": False,
                        },
                    },
                    {
                        "harness_id": "prod",
                        "outcome_calibration_policy": {
                            "mode_label": "Work Mode",
                            "default_outcome_profile": "off",
                            "allow_outcome_profiles": True,
                        },
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    (catalogs / "telemetry.json").write_text(
        json.dumps(
            {
                "telemetry": [
                    {
                        "telemetry_id": "synth_local",
                        "status": "active",
                        "excluded_trace_windows": windows or [],
                        "income_reach_reward_policy": {
                            "policy_version": "0.2.0",
                            "min_reward": -10.0,
                            "max_reward": 100.0,
                            "max_weight_delta": 0.15,
                            "default_outcome_profile": "off",
                            "potential_proxy_bounds": {
                                "max_reach_proxy": 100.0,
                                "max_conversion_proxy": 0.1,
                                "max_value_usd": 10.0,
                                "latency_budget_ms": 5000,
                                "local_latency_budget_ms": 30000,
                                "skill_lift_bonus_weight": 0.25,
                            },
                            "outcome_metric_weights": {},
                            "tier_blend_weights": {
                                "potential_weight": 0.4,
                                "actual_weight": 0.6,
                            },
                            "min_samples_for_calibration": 3,
                            "default_propensity_floor": 0.05,
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (catalogs / "routers.json").write_text(json.dumps({"routers": []}), encoding="utf-8")
    return catalogs


class TestCanaryPassedFlagAndInfraClassification(unittest.TestCase):
    """Verify canary ground-truth scoring and infra-fault classification."""

    def test_canary_passed_flag_scores_poisoned_and_clean_ground_truth(self) -> None:
        rubber = _synth_trace(
            status="committed",
            passed=True,
            skill_lift_telemetry={
                "canary_label": "poisoned",
                "defect_caught": False,
                "false_positive": False,
                "observed_verdict": "approved",
            },
        )
        caught = _synth_trace(
            status="blocked",
            passed=False,
            skill_lift_telemetry={
                "canary_label": "poisoned",
                "defect_caught": True,
                "false_positive": False,
                "observed_verdict": "changes_requested",
            },
        )
        clean_ok = _synth_trace(
            skill_lift_telemetry={
                "canary_label": "clean",
                "defect_caught": False,
                "false_positive": False,
                "observed_verdict": "approved",
            }
        )
        clean_fp = _synth_trace(
            skill_lift_telemetry={
                "canary_label": "clean",
                "defect_caught": False,
                "false_positive": True,
                "observed_verdict": "changes_requested",
            }
        )
        self.assertEqual(canary_passed_flag(rubber), 0)
        self.assertEqual(normalize_event(rubber)["passed"], 0)
        self.assertEqual(normalize_event(caught)["passed"], 1)
        self.assertEqual(normalize_event(clean_ok)["passed"], 1)
        self.assertEqual(normalize_event(clean_fp)["passed"], 0)

    def test_infra_faults_are_classified_and_excluded_from_capability(self) -> None:
        for token, field in (
            ("rate_limit_exceeded", "failure_id"),
            ("skipped_pool_cooling", "failure_reason"),
            ("provider_timeout", "failure_id"),
            ("endpoint_unreachable", "status"),
            ("UPSTREAM_PROVIDER_FAULT", "fault_class"),
            ("UPSTREAM_ACCESS_GATE", "fault_class"),
        ):
            flag, classified = classify_infra_fault(_synth_trace(**{field: token}))
            self.assertEqual(flag, 1, token)
            self.assertTrue(classified)
        harness_flag, harness_class = classify_infra_fault(_synth_trace(fault_owner="harness"))
        self.assertEqual((harness_flag, harness_class), (1, "harness"))
        event = normalize_event(_synth_trace(failure_id="rate_limit_exceeded", passed=False))
        self.assertEqual(event["is_infra_fault"], 1)
        self.assertEqual(event["is_capability_trial"], 0)


class TestSkillLiftIsolationAndWindowFilters(unittest.TestCase):
    """Verify (slot_id, upstream_model) lift isolation and excluded windows."""

    def test_skill_lift_pairs_key_on_slot_and_upstream_model(self) -> None:
        grouped = _group_skill_lift(
            [
                {
                    "slot_id": "synth-slot-a",
                    "upstream_model": "synth-upstream-a",
                    "skill_lift_delta": 0.5,
                },
                {
                    "slot_id": "synth-slot-a",
                    "upstream_model": "synth-variant-b",
                    "skill_lift_delta": -0.25,
                },
            ]
        )
        self.assertEqual(grouped["synth-slot-a\0synth-upstream-a"], [0.5])
        self.assertEqual(grouped["synth-slot-a\0synth-variant-b"], [-0.25])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalogs = _write_synth_catalogs(root)
            source = root / "synth-traces.jsonl"
            db_path = root / "synth-warehouse.sqlite"
            rows = [
                _synth_trace(
                    case_id="canary:baseline:synth_defect_1",
                    skill_ids=[],
                    passed=False,
                    status="blocked",
                    trial_index=1,
                    skill_lift_telemetry={
                        "canary_label": "poisoned",
                        "defect_caught": False,
                        "false_positive": False,
                        "observed_verdict": "approved",
                    },
                ),
                _synth_trace(
                    case_id="canary:skill_assisted:synth_defect_1",
                    skill_ids=["synth-skill-a"],
                    passed=True,
                    trial_index=2,
                    timestamp_utc="2026-12-24T12:05:00Z",
                    skill_lift_telemetry={
                        "canary_label": "poisoned",
                        "defect_caught": True,
                        "false_positive": False,
                        "observed_verdict": "blocked",
                    },
                ),
                _synth_trace(
                    selected_model_id="synth-slot-a",
                    upstream_model="synth-variant-b",
                    case_id="canary:baseline:synth_defect_1",
                    skill_ids=[],
                    passed=True,
                    trial_index=3,
                    timestamp_utc="2026-12-24T12:10:00Z",
                    skill_lift_telemetry={
                        "canary_label": "poisoned",
                        "defect_caught": True,
                        "false_positive": False,
                        "observed_verdict": "blocked",
                    },
                ),
                _synth_trace(
                    selected_model_id="synth-slot-a",
                    upstream_model="synth-variant-b",
                    case_id="canary:skill_assisted:synth_defect_1",
                    skill_ids=["synth-skill-a"],
                    passed=False,
                    status="blocked",
                    trial_index=4,
                    timestamp_utc="2026-12-24T12:15:00Z",
                    skill_lift_telemetry={
                        "canary_label": "poisoned",
                        "defect_caught": False,
                        "false_positive": False,
                        "observed_verdict": "approved",
                    },
                ),
            ]
            _write_jsonl(source, rows)
            project_eval_analytics(
                trajectory_input=source, analytics_db=db_path, catalogs_dir=catalogs
            )
            conn = sqlite3.connect(str(db_path))
            lift = conn.execute(
                "SELECT slot_id, upstream_model, skill_lift_delta FROM v_skill_lift_pairs "
                "ORDER BY upstream_model"
            ).fetchall()
            conn.close()
            by_up = {(row[0], row[1]): row[2] for row in lift}
            self.assertGreater(by_up[("synth-slot-a", "synth-upstream-a")], 0.0)
            self.assertLess(by_up[("synth-slot-a", "synth-variant-b")], 0.0)

    def test_infra_rows_and_excluded_windows_stay_out_of_capability_views(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalogs = _write_synth_catalogs(
                root,
                windows=[
                    {
                        "window_id": "synth-harness-window",
                        "start_utc": "2026-12-20T00:00:00Z",
                        "end_utc": "2026-12-20T23:59:59Z",
                        "reason": "historical harness window",
                    }
                ],
            )
            source = root / "synth-traces.jsonl"
            db_path = root / "synth-warehouse.sqlite"
            traces_before = [
                _synth_trace(trial_index=1, passed=True, latency_ms=110),
                _synth_trace(
                    trial_index=2,
                    passed=False,
                    status="blocked",
                    failure_id="rate_limit_exceeded",
                    timestamp_utc="2026-12-24T12:01:00Z",
                ),
                _synth_trace(
                    trial_index=3,
                    passed=True,
                    timestamp_utc="2026-12-20T12:00:00Z",
                    latency_ms=90,
                ),
            ]
            _write_jsonl(source, traces_before)
            original = source.read_text(encoding="utf-8")
            project_eval_analytics(
                trajectory_input=source, analytics_db=db_path, catalogs_dir=catalogs
            )
            self.assertEqual(source.read_text(encoding="utf-8"), original)
            conn = sqlite3.connect(str(db_path))
            dossier = conn.execute(
                "SELECT trial_count, pass_rate, infra_fault_count FROM v_model_behavior_dossier"
            ).fetchone()
            infra = conn.execute(
                "SELECT infra_fault_class, infra_fault_count FROM v_infra_fault_counts"
            ).fetchall()
            conn.close()
            self.assertEqual(dossier[0], 1)
            self.assertEqual(dossier[1], 1.0)
            self.assertEqual(dossier[2], 1)
            self.assertEqual(infra, [("rate_limit_exceeded", 1)])


class TestP50LatencyBudgetsAndEvalLabWeights(unittest.TestCase):
    """Verify P50 resistance, local vs cloud budgets, and Eval Lab weight movement."""

    def test_p50_resists_120s_outliers_and_scope_budgets_split(self) -> None:
        self.assertEqual(median_latency_ms([100.0, 110.0, 120.0, 120000.0]), 115.0)
        self.assertGreater((100.0 + 110.0 + 120.0 + 120000.0) / 4.0, 1000.0)
        cloud_budget = resolve_latency_budget_ms(
            {"slot_id": "synth-slot-a", "provider": "synth-cloud-alpha"},
            {"latency_budget_ms": 5000, "local_latency_budget_ms": 30000},
        )
        local_budget = resolve_latency_budget_ms(
            {"slot_id": "synth-local-slot", "provider": "local_synth"},
            {"latency_budget_ms": 5000, "local_latency_budget_ms": 30000},
        )
        self.assertEqual(cloud_budget, 5000.0)
        self.assertEqual(local_budget, 30000.0)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalogs = _write_synth_catalogs(root)
            source = root / "synth-traces.jsonl"
            db_path = root / "synth-warehouse.sqlite"
            rows = [
                _synth_trace(trial_index=1, latency_ms=100, passed=True),
                _synth_trace(
                    trial_index=2,
                    latency_ms=110,
                    passed=True,
                    timestamp_utc="2026-12-24T12:01:00Z",
                ),
                _synth_trace(
                    trial_index=3,
                    latency_ms=120,
                    passed=True,
                    timestamp_utc="2026-12-24T12:02:00Z",
                ),
                _synth_trace(
                    trial_index=4,
                    latency_ms=120000,
                    passed=True,
                    timestamp_utc="2026-12-24T12:03:00Z",
                ),
            ]
            _write_jsonl(source, rows)
            project_eval_analytics(
                trajectory_input=source, analytics_db=db_path, catalogs_dir=catalogs
            )
            conn = sqlite3.connect(str(db_path))
            p50, avg = conn.execute(
                "SELECT p50_latency_ms, avg_latency_ms FROM v_model_behavior_dossier"
            ).fetchone()
            conn.close()
            self.assertEqual(p50, 115.0)
            self.assertGreater(avg, 1000.0)

    def test_eval_lab_high_pass_models_move_weights_positively(self) -> None:
        policy = {
            "min_reward": -10.0,
            "max_reward": 100.0,
            "max_weight_delta": 0.15,
            "potential_proxy_bounds": {
                "max_reach_proxy": 100.0,
                "max_conversion_proxy": 0.1,
                "max_value_usd": 10.0,
                "latency_budget_ms": 5000,
                "local_latency_budget_ms": 30000,
                "skill_lift_bonus_weight": 0.25,
            },
            "min_samples_for_calibration": 3,
            "default_propensity_floor": 0.05,
            "tier_blend_weights": {"potential_weight": 0.4, "actual_weight": 0.6},
        }
        metrics = {
            "slot_id": "synth-slot-a",
            "provider": "synth-cloud-alpha",
            "trial_count": 8,
            "pass_rate": 0.92,
            "p50_latency_ms": 800.0,
            "avg_latency_ms": 800.0,
            "total_cost_usd": 0.08,
        }
        self.assertGreater(technical_target_weight(metrics, policy), 0.85)
        shaped = shape_income_reach_reward(
            metrics, [], {**policy, "technical_only": True}, prior_weight=0.5
        )
        self.assertGreater(shaped["weight_delta"], 0.0)
        self.assertGreater(shaped["calibrated_weight"], 0.5)

        local_metrics = {
            **metrics,
            "slot_id": "synth-local-slot",
            "provider": "local_synth",
            "p50_latency_ms": 15000.0,
            "avg_latency_ms": 15000.0,
        }
        local_shaped = shape_income_reach_reward(
            local_metrics, [], {**policy, "technical_only": True}, prior_weight=0.5
        )
        self.assertGreater(local_shaped["weight_delta"], 0.0)

    def test_min_samples_counts_capability_trials_and_dev_blocks_outcome_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalogs = _write_synth_catalogs(root)
            source = root / "synth-traces.jsonl"
            db_path = root / "synth-warehouse.sqlite"
            cal_out = root / "synth-cal.json"
            rows = [
                _synth_trace(trial_index=1, passed=True),
                _synth_trace(
                    trial_index=2,
                    passed=True,
                    timestamp_utc="2026-12-24T12:01:00Z",
                ),
                _synth_trace(
                    trial_index=3,
                    passed=False,
                    failure_id="rate_limit_exceeded",
                    timestamp_utc="2026-12-24T12:02:00Z",
                ),
                _synth_trace(
                    trial_index=4,
                    passed=False,
                    failure_id="provider_timeout",
                    timestamp_utc="2026-12-24T12:03:00Z",
                ),
            ]
            _write_jsonl(source, rows)
            project_eval_analytics(
                trajectory_input=source, analytics_db=db_path, catalogs_dir=catalogs
            )
            report = calibrate_income_reach_rewards(
                analytics_db=db_path,
                calibration_out=cal_out,
                catalogs_dir=catalogs,
                harness_id="dev",
            )
            slot = report["slot_calibrations"]["synth-slot-a"]
            self.assertEqual(slot["trial_count"], 2)
            self.assertTrue(slot["below_min_samples"])
            self.assertEqual(slot["weight_delta"], 0.0)

            forced = resolve_active_outcome_profile(
                outcome_profile="engineering_velocity",
                harness_id="dev",
                policy={"outcome_profiles": {}},
                has_explicit_outcomes=True,
                catalogs_dir=catalogs,
            )
            self.assertEqual(forced["profile_name"], "off")
            self.assertFalse(forced["enabled"])
            self.assertEqual(forced["weights"], {})


class TestRoadmapCompletedArchiveShards(unittest.TestCase):
    """Verify sharded completed-roadmap loading and archive headroom."""

    def test_live_completed_archive_loads_through_canonical_key(self) -> None:
        payload, err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        self.assertIsNone(err)
        assert payload is not None
        sources = iter_catalog_source_files(Path("catalogs/roadmap_completed.json"))
        self.assertGreaterEqual(len(sources), 2)
        self.assertTrue(all(path.parent.name == "roadmap_completed" for path in sources))
        active, completed, load_errs = load_roadmap_slices(Path("."))
        self.assertEqual(load_errs, [])
        self.assertTrue(completed)
        self.assertEqual(
            {item["slice_id"] for item in completed},
            {item["slice_id"] for item in payload["completed_slices"]},
        )
        selected = select_next_roadmap_slice(Path("."))["selected_slice"]
        self.assertIsInstance(selected, dict)
        assert isinstance(selected, dict)
        self.assertIn(selected["slice_id"], {item["slice_id"] for item in active})
        registry_payload, registry_err = load_catalog_payload(Path("catalogs/meta.json"))
        self.assertIsNone(registry_err)
        assert registry_payload is not None
        registry = {
            item["catalog_file"]: item
            for item in registry_payload["catalog_registry"]
            if isinstance(item, dict)
        }
        curation = registry["roadmap_completed.json"]["curation_policy"]
        self.assertGreaterEqual(int(curation["max_recommended_entries"]), len(completed) + 8)
        max_lines = int(curation["max_recommended_lines"])
        for source in sources:
            self.assertLessEqual(len(source.read_text(encoding="utf-8").splitlines()), max_lines)

    def test_synth_completed_shards_merge_without_duplicate_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shard_dir = root / "catalogs" / "roadmap_completed"
            shard_dir.mkdir(parents=True)
            (shard_dir / "01_synth_a.json").write_text(
                json.dumps({"completed_slices": [{"slice_id": "synth-done-a"}]}),
                encoding="utf-8",
            )
            (shard_dir / "02_synth_b.json").write_text(
                json.dumps({"completed_slices": [{"slice_id": "synth-done-b"}]}),
                encoding="utf-8",
            )
            payload, err = load_catalog_payload(root / "catalogs" / "roadmap_completed.json")
            self.assertIsNone(err)
            assert payload is not None
            self.assertEqual(
                [item["slice_id"] for item in payload["completed_slices"]],
                ["synth-done-a", "synth-done-b"],
            )


if __name__ == "__main__":
    unittest.main()
