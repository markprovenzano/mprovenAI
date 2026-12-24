"""Unit tests for RL income-reach reward calibration and warehouse hygiene fixes."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters.analytics_parts.income_reach import (
    compute_actual_outcome_value,
    compute_potential_income_ev,
    load_income_reach_policy,
    shape_income_reach_reward,
)
from adapters.analytics_parts.paths import (
    REACH_OUTCOMES_PATH_ENV,
    REWARD_CALIBRATION_PATH_ENV,
    resolve_reach_outcomes_path,
    resolve_reward_calibration_path,
)
from adapters.analytics_parts.project import project_eval_analytics
from adapters.analytics_parts.reward_loop import (
    calibrate_income_reach_rewards,
    read_warehouse_views,
)
from adapters.eval_parts.cli import _benchmark_trace_target
from adapters.eval_sweep import main as eval_sweep_main

from mprovenAI.harness.catalog_hygiene import load_roadmap_slices
from mprovenAI.harness.gates import negative_framing_detector
from mprovenAI.harness.runtime_policy import select_next_roadmap_slice
from mprovenAI.harness.validate import load_schema, validate_payload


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
        "timestamp_utc": "2026-12-24T12:00:00Z",
        "latency_ms": 120,
        "ttft_ms": 20,
        "output_tokens": 24,
        "input_tokens": 12,
        "estimated_cost_usd": 0.05,
        "trial_index": 1,
        "passed": True,
        "skill_ids": ["synth-skill-lift"],
        "case_id": "synth-case-1",
        "suite_id": "synth-suite",
        "split": "dev",
    }
    payload.update(fields)
    return payload


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _write_synth_catalogs(root: Path) -> Path:
    catalogs = root / "catalogs"
    models_dir = catalogs / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    (models_dir / "01_synth_slots.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "model_id": "synth-slot-a",
                        "provider": "synth-provider-alpha",
                        "upstream_model": "synth-upstream-alpha",
                        "rl_prior_weight": 0.5,
                    },
                    {
                        "model_id": "synth-slot-b",
                        "provider": "synth-provider-beta",
                        "upstream_model": "synth-upstream-beta",
                        "rl_prior_weight": 0.4,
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
                        "income_reach_reward_policy": {
                            "policy_version": "0.1.0",
                            "min_reward": -5.0,
                            "max_reward": 50.0,
                            "max_weight_delta": 0.12,
                            "potential_proxy_bounds": {
                                "max_reach_proxy": 50.0,
                                "max_conversion_proxy": 0.1,
                                "max_value_usd": 10.0,
                                "latency_budget_ms": 1000,
                                "skill_lift_bonus_weight": 0.2,
                            },
                            "actual_outcome_weights": {
                                "github_star_usd": 1.0,
                                "github_fork_usd": 2.0,
                                "x_engagement_usd": 0.1,
                                "digital_product_sale_multiplier": 1.0,
                                "grant_contract_win_multiplier": 0.5,
                            },
                            "tier_blend_weights": {
                                "potential_weight": 0.4,
                                "actual_weight": 0.6,
                            },
                            "min_samples_for_calibration": 2,
                            "default_propensity_floor": 0.05,
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (catalogs / "routers.json").write_text(
        json.dumps(
            {
                "routers": [
                    {
                        "router_id": "synth_bandit",
                        "status": "planned",
                        "income_reach_reward_policy": {
                            "policy_version": "0.1.0",
                            "min_reward": -4.0,
                            "max_reward": 40.0,
                            "max_weight_delta": 0.1,
                            "reward_weights": {
                                "potential_ev_weight": 0.35,
                                "actual_outcome_weight": 0.35,
                                "skill_lift_weight": 0.15,
                                "cost_efficiency_weight": 0.08,
                                "latency_efficiency_weight": 0.07,
                            },
                            "require_redacted_propensity": True,
                            "safety_bounds_locked": True,
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    return catalogs


class TestWarehouseHygieneAndRewardLoop(unittest.TestCase):
    """Verify live-hygiene fixes, bounded two-tier rewards, redaction, and CLI wiring."""

    def test_catalog_schemas_validate_income_reach_extensions(self) -> None:
        for catalog_rel, schema_rel in (
            ("catalogs/telemetry.json", "catalogs/schemas/telemetry.json"),
            ("catalogs/routers.json", "catalogs/schemas/routers.json"),
        ):
            payload = json.loads(Path(catalog_rel).read_text(encoding="utf-8"))
            schema = load_schema(Path(schema_rel))
            self.assertEqual(validate_payload(payload, schema), [])

    def test_slot_provider_and_upstream_enrichment_from_sharded_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalogs = _write_synth_catalogs(root)
            source = root / "synth-traces.jsonl"
            db_path = root / "synth-warehouse.sqlite"
            before = (catalogs / "models" / "01_synth_slots.json").read_text(encoding="utf-8")
            _write_jsonl(
                source,
                [
                    _synth_trace(
                        checker_evaluation={
                            "drafter_model_id": "synth-slot-a",
                            "checker_model_id": "synth-slot-b",
                            "agreement_status": "agreed",
                            "gate_passed": True,
                            "gate_hit_count": 0,
                            "checker_latency_ms": 15,
                        }
                    )
                ],
            )
            report = project_eval_analytics(
                trajectory_input=source, analytics_db=db_path, catalogs_dir=catalogs
            )
            self.assertFalse(report["catalogs_mutated"])
            self.assertEqual(
                (catalogs / "models" / "01_synth_slots.json").read_text(encoding="utf-8"), before
            )
            conn = sqlite3.connect(str(db_path))
            rows = dict(
                conn.execute(
                    "SELECT slot_id, provider || '|' || upstream_model "
                    "FROM dim_models WHERE is_current = 1"
                ).fetchall()
            )
            conn.close()
            self.assertEqual(rows["synth-slot-a"], "synth-provider-alpha|synth-upstream-alpha")
            self.assertEqual(rows["synth-slot-b"], "synth-provider-beta|synth-upstream-beta")

    def test_reviewer_canaries_default_trace_target_resolution(self) -> None:
        self.assertEqual(
            _benchmark_trace_target(
                "custom/trace.jsonl", benchmarking=False, reviewer_canaries=True
            ),
            "custom/trace.jsonl",
        )
        self.assertIsNone(_benchmark_trace_target(None, benchmarking=False, reviewer_canaries=True))
        with patch.dict(os.environ, {"MPROVEN_EVAL_TRACE_PATH": "synth/override.jsonl"}):
            self.assertEqual(
                _benchmark_trace_target(None, benchmarking=False, reviewer_canaries=True),
                "synth/override.jsonl",
            )
        with patch.dict(os.environ, {"MPROVEN_EVAL_TRACE_PATH": ""}, clear=False):
            with patch.dict(sys.modules, {}, clear=False):
                sys.modules.pop("unittest", None)
                resolved = _benchmark_trace_target(None, benchmarking=False, reviewer_canaries=True)
            self.assertEqual(resolved, str(Path("ledger/eval_traces.jsonl")))

    def test_two_tier_potential_and_actual_rewards_and_safety_clamping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            catalogs = _write_synth_catalogs(Path(tmp))
            policy = load_income_reach_policy(catalogs_dir=catalogs)
            self.assertEqual(policy["min_reward"], -4.0)
            self.assertEqual(policy["max_reward"], 40.0)
            self.assertEqual(policy["max_weight_delta"], 0.1)

            tier1 = compute_potential_income_ev(
                {
                    "reach_proxy": 20.0,
                    "conversion_proxy": 0.1,
                    "value_usd": 10.0,
                    "compute_cost_usd": 2.0,
                    "pass_rate": 0.9,
                },
                policy,
            )
            self.assertEqual(tier1["potential_ev_usd"], 18.0)
            self.assertFalse(tier1["clamped"])

            tier1_low = compute_potential_income_ev(
                {
                    "reach_proxy": 0.0,
                    "conversion_proxy": 0.0,
                    "value_usd": 0.0,
                    "compute_cost_usd": 99.0,
                },
                policy,
            )
            self.assertEqual(tier1_low["potential_ev_usd"], -4.0)
            self.assertTrue(tier1_low["clamped"])

            tier2 = compute_actual_outcome_value(
                [
                    {
                        "slot_id": "synth-slot-a",
                        "github_stars": 5,
                        "github_forks": 2,
                        "x_engagements": 10,
                        "digital_product_sales_usd": 12.0,
                        "grant_contract_wins_usd": 8.0,
                    }
                ],
                policy,
            )
            self.assertEqual(tier2["actual_outcome_usd"], 26.0)
            self.assertFalse(tier2["clamped"])

            tier2_high = compute_actual_outcome_value(
                [{"slot_id": "synth-slot-a", "digital_product_sales_usd": 5000.0}],
                policy,
            )
            self.assertEqual(tier2_high["actual_outcome_usd"], 40.0)
            self.assertTrue(tier2_high["clamped"])

            shaped = shape_income_reach_reward(
                {
                    "reach_proxy": 20.0,
                    "conversion_proxy": 0.1,
                    "value_usd": 10.0,
                    "compute_cost_usd": 2.0,
                },
                [{"slot_id": "synth-slot-a", "digital_product_sales_usd": 5000.0}],
                policy,
                prior_weight=0.2,
                propensity_score=0.01,
            )
            reward_obj = shaped["income_reach_reward"]
            self.assertLessEqual(abs(shaped["weight_delta"]), 0.1)
            self.assertEqual(reward_obj["propensity_score"], 0.05)
            self.assertTrue(reward_obj["bounded_clamped"])
            traj = _synth_trace(income_reach_reward=reward_obj)
            for extra in ("passed", "case_id", "suite_id", "split", "ttft_ms", "trial_index"):
                traj.pop(extra, None)
            traj_schema = load_schema(Path("catalogs/schemas/rl_trajectory_record.json"))
            self.assertEqual(validate_payload(traj, traj_schema), [])

    def test_warehouse_views_redaction_and_calibration_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalogs = _write_synth_catalogs(root)
            traces = root / "synth-traces.jsonl"
            db_path = root / "synth-warehouse.sqlite"
            outcomes_path = root / "synth-outcomes.jsonl"
            out_path = root / "synth-calibration.json"
            secret = "sk-" + ("z" * 32)
            _write_jsonl(
                traces,
                [
                    _synth_trace(skill_ids=["synth-skill-lift"], passed=True, trial_index=1),
                    _synth_trace(
                        skill_ids=[],
                        passed=False,
                        status="blocked",
                        trial_index=2,
                        timestamp_utc="2026-12-25T12:00:00Z",
                    ),
                ],
            )
            project_eval_analytics(
                trajectory_input=traces, analytics_db=db_path, catalogs_dir=catalogs
            )
            views = read_warehouse_views(db_path)
            self.assertEqual(len(views["v_model_behavior_dossier"]), 1)
            self.assertEqual(len(views["v_skill_lift_pairs"]), 1)
            self.assertEqual(len(views["v_model_daily_drift"]), 2)

            _write_jsonl(
                outcomes_path,
                [
                    {
                        "slot_id": "synth-slot-a",
                        "github_stars": 4,
                        "notes": f"contact user@example.com token {secret}",
                    }
                ],
            )
            report = calibrate_income_reach_rewards(
                analytics_db=db_path,
                reach_outcomes=outcomes_path,
                calibration_out=out_path,
                catalogs_dir=catalogs,
            )
            self.assertEqual(report["status"], "ok")
            self.assertFalse(report["catalogs_mutated"])
            self.assertEqual(report["slots_calibrated"], 1)
            self.assertEqual(report["outcomes_loaded"], 1)
            slot_cal = report["slot_calibrations"]["synth-slot-a"]
            self.assertEqual(slot_cal["provider"], "synth-provider-alpha")
            self.assertEqual(slot_cal["daily_drift_days"], 2)
            self.assertGreater(slot_cal["avg_skill_lift_delta"], 0.0)
            written = out_path.read_text(encoding="utf-8")
            self.assertNotIn(secret, written)
            self.assertNotIn("user@example.com", written)

    def test_catalogs_write_guard_and_env_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalogs = root / "catalogs"
            catalogs.mkdir()
            with self.assertRaises(ValueError):
                resolve_reach_outcomes_path(catalogs / "outcomes.jsonl", catalogs_dir=catalogs)
            with self.assertRaises(ValueError):
                resolve_reward_calibration_path(catalogs / "cal.json", catalogs_dir=catalogs)
            custom_out = root / "env-cal.json"
            custom_outcomes = root / "env-outcomes.jsonl"
            with patch.dict(
                os.environ,
                {
                    REACH_OUTCOMES_PATH_ENV: str(custom_outcomes),
                    REWARD_CALIBRATION_PATH_ENV: str(custom_out),
                },
                clear=False,
            ):
                self.assertEqual(resolve_reach_outcomes_path(), custom_outcomes.resolve())
                self.assertEqual(resolve_reward_calibration_path(), custom_out.resolve())

    def test_offline_cli_calibrate_rewards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalogs = _write_synth_catalogs(root)
            traces = root / "synth-traces.jsonl"
            db_path = root / "synth-warehouse.sqlite"
            outcomes = root / "synth-outcomes.json"
            cal_out = root / "synth-calibration.json"
            _write_jsonl(traces, [_synth_trace()])
            outcomes.write_text(
                json.dumps(
                    {
                        "outcomes": [
                            {
                                "slot_id": "synth-slot-a",
                                "github_forks": 3,
                                "grant_contract_wins_usd": 10.0,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            project_eval_analytics(
                trajectory_input=traces, analytics_db=db_path, catalogs_dir=catalogs
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = eval_sweep_main(
                    [
                        "--calibrate-rewards",
                        "--analytics-db",
                        str(db_path),
                        "--reach-outcomes",
                        str(outcomes),
                        "--calibration-out",
                        str(cal_out),
                    ],
                    catalogs_dir=catalogs,
                )
            self.assertEqual(rc, 0)
            card = buf.getvalue()
            self.assertIn("Slots calibrated: 1", card)
            self.assertIn("Catalogs mutated: False", card)
            self.assertEqual(negative_framing_detector(card), [])

            json_buf = io.StringIO()
            with redirect_stdout(json_buf):
                rc_json = eval_sweep_main(
                    [
                        "--calibrate-rewards",
                        "--analytics-db",
                        str(db_path),
                        "--reach-outcomes",
                        str(outcomes),
                        "--calibration-out",
                        str(cal_out),
                        "--json",
                    ],
                    catalogs_dir=catalogs,
                )
            self.assertEqual(rc_json, 0)
            payload = json.loads(json_buf.getvalue())
            self.assertEqual(payload["mode"], "income_reach_reward_calibration")
            self.assertFalse(payload["catalogs_mutated"])
            self.assertTrue(cal_out.is_file())

    def test_roadmap_archives_reward_loop_and_records_pr143_commit(self) -> None:
        active, completed, errs = load_roadmap_slices(Path("."))
        self.assertEqual(errs, [])
        active_ids = {item["slice_id"] for item in active}
        completed_by_id = {item["slice_id"]: item for item in completed}
        self.assertNotIn("rl-income-reach-reward-loop", active_ids)
        archived = completed_by_id["rl-income-reach-reward-loop"]
        self.assertEqual(archived["pr_ref"], "#144")
        self.assertEqual(archived["status"], "completed")
        self.assertEqual(
            completed_by_id["eval-analytics-db-projection"]["merged_commit"],
            "17450ec1924ea41b2864b51c1b2f1120d7ca9dfe",
        )
        selected = select_next_roadmap_slice(Path("."))["selected_slice"]
        self.assertIsInstance(selected, dict)
        assert isinstance(selected, dict)
        self.assertIn(selected["slice_id"], active_ids)


if __name__ == "__main__":
    unittest.main()
