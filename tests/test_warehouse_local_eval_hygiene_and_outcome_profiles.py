"""Synthetic unit tests for warehouse hygiene, local GPU ordering, access gates, and profiles."""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from collections.abc import Mapping
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from adapters.analytics_parts.income_reach import (
    compute_actual_outcome_value,
    load_income_reach_policy,
)
from adapters.analytics_parts.normalize import load_model_slot_index, normalize_event
from adapters.analytics_parts.project import project_eval_analytics
from adapters.analytics_parts.reward_loop import calibrate_income_reach_rewards
from adapters.contracts import EnvSecretResolver
from adapters.eval_parts.execution.job_guards import SlotFaultShortCircuit
from adapters.eval_parts.execution.jobs import CheckerHealth, _execute_job, run_scheduled_jobs
from adapters.eval_parts.scheduling.cases import schedule_sweep_jobs
from adapters.eval_parts.scheduling.exploration import (
    is_chat_capable_model,
    load_non_chat_model_patterns,
    plan_exploration_rotation,
)
from adapters.eval_sweep import main as eval_sweep_main
from adapters.model_check_parts.fault_attribution import FAULT_UPSTREAM_ACCESS_GATE
from adapters.model_check_parts.runner import run_model_check
from adapters.transport import HttpTransportResponse

from mprovenAI.harness.catalog_hygiene import load_catalog_payload, load_roadmap_slices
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


def _write_synth_catalogs(root: Path) -> Path:
    catalogs = root / "catalogs"
    models_dir = catalogs / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    (models_dir / "01_synth.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "model_id": "synth-slot-a",
                        "provider": "synth-prov-alpha",
                        "upstream_model": "synth-up-alpha",
                        "rl_prior_weight": 0.5,
                    },
                    {
                        "model_id": "synth-slot-b",
                        "provider": "synth-prov-beta",
                        "upstream_model": "synth-up-beta",
                        "rl_prior_weight": 0.5,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    (catalogs / "models_retired.json").write_text(
        json.dumps(
            {
                "retired_models": [
                    {
                        "slot_id": "synth-slot-retired",
                        "provider": "synth-prov-gamma",
                        "upstream_model": "synth-up-retired",
                        "retired_reason": "deprecated_or_unavailable",
                        "retired_at": "2026-12-20",
                    }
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
                            "available_profiles": ["off"],
                        },
                    },
                    {
                        "harness_id": "prod",
                        "outcome_calibration_policy": {
                            "mode_label": "Work Mode",
                            "default_outcome_profile": "off",
                            "allow_outcome_profiles": True,
                            "available_profiles": [
                                "off",
                                "engineering_velocity",
                                "synth_custom_profile",
                            ],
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
                                "skill_lift_bonus_weight": 0.25,
                            },
                            "outcome_metric_weights": {},
                            "outcome_profiles": {
                                "off": {
                                    "enabled": False,
                                    "description": "Eval Lab pure technical evaluation.",
                                    "outcome_metric_weights": {},
                                },
                                "engineering_velocity": {
                                    "enabled": True,
                                    "description": "Work Mode engineering metrics.",
                                    "outcome_metric_weights": {
                                        "merged_prs": 5.0,
                                        "resolved_issues": 3.0,
                                    },
                                },
                                "synth_custom_profile": {
                                    "enabled": True,
                                    "description": "Custom domain-agnostic metrics.",
                                    "outcome_metric_weights": {
                                        "synth_tickets_closed": 4.0,
                                        "synth_docs_shipped": 2.0,
                                    },
                                },
                            },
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
    (catalogs / "onboarding_profiles.json").write_text(
        json.dumps(
            {
                "non_chat_model_patterns": ["audio", "tts", "stt", "embed", "whisper", "rerank"],
                "access_gate_error_patterns": ["requires terms acceptance", "org admin"],
                "profiles": [],
            }
        ),
        encoding="utf-8",
    )
    return catalogs


class TestWarehouseScd2AndSkillLiftHygiene(unittest.TestCase):
    """Verify reviewer-hash isolation, variant SCD2 isolation, retired fallback, and lift SQL."""

    def test_cross_provider_reviews_and_variant_probes_preserve_dossier_without_churn(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalogs = _write_synth_catalogs(root)
            source = root / "synth-traces.jsonl"
            db_path = root / "synth-warehouse.sqlite"
            rows = [
                _synth_trace(
                    selected_model_id="synth-slot-b",
                    quantization="unspecified",
                    context_window=0,
                    trial_index=1,
                    timestamp_utc="2026-12-24T10:00:00Z",
                ),
                _synth_trace(
                    selected_model_id="synth-slot-a",
                    quantization="synth-q4",
                    context_window=32768,
                    provider_listing_hash="synth-drafter-listing-hash",
                    trial_index=2,
                    timestamp_utc="2026-12-24T11:00:00Z",
                    checker_evaluation={
                        "drafter_model_id": "synth-slot-a",
                        "checker_model_id": "synth-slot-b",
                        "agreement_status": "agreed",
                        "gate_passed": True,
                        "gate_hit_count": 0,
                        "checker_latency_ms": 12,
                    },
                ),
                _synth_trace(
                    selected_model_id="synth-slot-a",
                    upstream_model="synth-explore-candidate-v1",
                    quantization="unspecified",
                    context_window=0,
                    trial_index=3,
                    timestamp_utc="2026-12-24T12:00:00Z",
                ),
            ]
            _write_jsonl(source, rows)
            project_eval_analytics(
                trajectory_input=source, analytics_db=db_path, catalogs_dir=catalogs
            )
            conn = sqlite3.connect(str(db_path))
            b_rows = conn.execute(
                "SELECT provider, upstream_model, quantization, context_window, is_current "
                "FROM dim_models WHERE slot_id = ?",
                ("synth-slot-b",),
            ).fetchall()
            a_rows = conn.execute(
                "SELECT upstream_model, is_current FROM dim_models "
                "WHERE slot_id = ? ORDER BY model_sk",
                ("synth-slot-a",),
            ).fetchall()
            dossier = dict(
                conn.execute(
                    "SELECT slot_id || '|' || upstream_model, trial_count "
                    "FROM v_model_behavior_dossier"
                ).fetchall()
            )
            conn.close()
            self.assertEqual(len(b_rows), 1)
            self.assertEqual(b_rows[0], ("synth-prov-beta", "synth-up-beta", "unspecified", 0, 1))
            self.assertEqual(a_rows, [("synth-up-alpha", 1), ("synth-explore-candidate-v1", 1)])
            self.assertEqual(dossier["synth-slot-b|synth-up-beta"], 1)
            self.assertEqual(dossier["synth-slot-a|synth-up-alpha"], 1)
            self.assertEqual(dossier["synth-slot-a|synth-explore-candidate-v1"], 1)

    def test_retired_slot_fallback_and_isolated_reviewer_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            catalogs = _write_synth_catalogs(Path(tmp))
            index = load_model_slot_index(catalogs_dir=catalogs)
            self.assertEqual(index["synth-slot-retired"]["provider"], "synth-prov-gamma")
            ev = normalize_event(
                _synth_trace(
                    selected_model_id="synth-slot-retired",
                    provider_listing_hash="synth-drafter-hash",
                    quantization="synth-q8",
                    context_window=65536,
                    checker_evaluation={
                        "drafter_model_id": "synth-slot-retired",
                        "checker_model_id": "synth-slot-b",
                        "agreement_status": "agreed",
                        "gate_passed": True,
                        "gate_hit_count": 0,
                    },
                ),
                model_slot_index=index,
            )
            self.assertEqual(ev["provider"], "synth-prov-gamma")
            self.assertEqual(ev["reviewer_provider"], "synth-prov-beta")
            self.assertNotEqual(ev["reviewer_provider_listing_hash"], "synth-drafter-hash")

    def test_skill_lift_pairs_ignores_unrelated_benchmark_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalogs = _write_synth_catalogs(root)
            source = root / "synth-traces.jsonl"
            db_path = root / "synth-warehouse.sqlite"
            rows = [
                # 10 unrelated golden benchmark passes (no skills) that previously caused inversion
                *[
                    _synth_trace(
                        case_id=f"synth_bench_{i}",
                        skill_ids=[],
                        passed=True,
                        trial_index=i + 1,
                        timestamp_utc=f"2026-12-24T10:{i:02d}:00Z",
                    )
                    for i in range(10)
                ],
                # Paired canary baseline: 0% pass (fails poisoned case)
                _synth_trace(
                    case_id="canary:baseline:synth_defect_1",
                    skill_ids=[],
                    passed=False,
                    status="blocked",
                    trial_index=20,
                    timestamp_utc="2026-12-24T11:00:00Z",
                ),
                # Paired canary skill_assisted: 100% pass -> true lift = +1.0!
                _synth_trace(
                    case_id="canary:skill_assisted:synth_defect_1",
                    skill_ids=["synth-skill-a"],
                    passed=True,
                    status="committed",
                    trial_index=21,
                    timestamp_utc="2026-12-24T11:05:00Z",
                ),
            ]
            _write_jsonl(source, rows)
            project_eval_analytics(
                trajectory_input=source, analytics_db=db_path, catalogs_dir=catalogs
            )
            conn = sqlite3.connect(str(db_path))
            lift = conn.execute(
                "SELECT slot_id, skill_id, skill_pass_rate, baseline_pass_rate, skill_lift_delta "
                "FROM v_skill_lift_pairs"
            ).fetchall()
            conn.close()
            self.assertEqual(lift, [("synth-slot-a", "synth-skill-a", 1.0, 0.0, 1.0)])


class TestLocalGpuLockStarvationAndVramOrdering(unittest.TestCase):
    """Verify local_lock timeout isolation and VRAM-safe (slot_id, upstream_model) grouping."""

    def test_queued_local_jobs_do_not_burn_timeout_waiting_for_local_lock(self) -> None:
        local_lock = threading.Lock()
        log_lock = threading.Lock()
        short_circuit = SlotFaultShortCircuit()
        health = CheckerHealth()

        def slow_runner(_p: str, _i: str, **kw: Any) -> dict[str, Any]:
            time.sleep(0.18)
            sid = str(kw["drafter_slot_id"])
            return {
                "status": "ok",
                "agreement_status": "agreed",
                "drafter": {"status": "ok", "latency_ms": 180, "output_tokens": 12},
                "mismatch_checker": {
                    "status": "ok",
                    "parsed_json": {
                        "verdict": "approved",
                        "mismatches": [],
                        "unverified_claims": [],
                        "scope_violations": [],
                        "blocking_gate_ids": [],
                        "confidence": 0.9,
                        "plain_english_summary": "Verified.",
                    },
                },
                "gates": {"passed": True},
                "metrics": {"total_latency_ms": 180},
                "rl_trajectory_record": {"reward_signal": 1.0, "selected_model_id": sid},
            }

        ctx: dict[str, Any] = {
            "local_slot_set": {"synth-local-1"},
            "models_catalog": {"models": []},
            "backends": {},
            "preferred_secret_backend": None,
            "gate_loop_runner": slow_runner,
            "custom_gate_loop_runner": True,
            "trajectory_log_path": None,
            "catalogs_dir": None,
            "discovery": {"scope": "local"},
            "budget_tracker": None,
            "job_timeout_seconds": 0.30,
            "rotate_checker": False,
            "shared_loop_kwargs": {},
        }
        job_a: dict[str, Any] = {
            "pass_index": 1,
            "tested_role": "drafter",
            "slot_id": "synth-local-1",
            "display_slot_id": "synth-local-1",
            "checker_slot_id": "synth-cloud-1",
            "case": {
                "case_id": "synth-c1",
                "step_name": "synth_step_1",
                "prompt": "p",
                "input_text": "i",
                "checker_prompt": "cp",
            },
        }
        job_b: dict[str, Any] = {
            **job_a,
            "case": {**dict(job_a["case"]), "case_id": "synth-c2"},
        }
        results: list[dict[str, Any] | None] = [None, None]

        def worker(idx: int, job: Mapping[str, Any]) -> None:
            results[idx] = _execute_job(
                job,
                ctx=ctx,
                health=health,
                short_circuit=short_circuit,
                local_lock=local_lock,
                log_lock=log_lock,
                pending_canaries=[],
            )

        t1 = threading.Thread(target=worker, args=(0, job_a))
        t2 = threading.Thread(target=worker, args=(1, job_b))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        # Total wall time ~0.36s > 0.30s timeout, yet BOTH jobs succeed cleanly (zero starvation).
        for res in results:
            self.assertIsNotNone(res)
            assert res is not None
            self.assertEqual(res["status"], "ok")
            self.assertFalse(res.get("job_timed_out", False))

    def test_local_jobs_schedule_and_execute_grouped_by_slot_and_upstream_model(self) -> None:
        discovery = {
            "selected_slots": ["synth-local-b", "synth-local-a"],
            "all_ready_slots": ["synth-local-b", "synth-local-a", "synth-cloud-chk"],
            "all_ready_local_slots": ["synth-local-b", "synth-local-a"],
            "all_ready_cloud_slots": ["synth-cloud-chk"],
            "resolved_local_models": {
                "synth-local-a": "synth-tag-a",
                "synth-local-b": "synth-tag-b",
            },
            "slot_upstream_models": {
                "synth-local-a": "synth-tag-a",
                "synth-local-b": "synth-tag-b",
            },
        }
        cases = [
            {
                "case_id": f"synth-case-{i}",
                "step_name": f"synth_step_{i}",
                "prompt": "p",
                "input_text": "i",
                "checker_prompt": "cp",
            }
            for i in (1, 2, 3)
        ]
        scheduled = schedule_sweep_jobs(
            discovery, cases, passes=1, checker_slot_id="synth-cloud-chk", rotate_checker=False
        )
        sched_order = [j["slot_id"] for j in scheduled]
        self.assertEqual(
            sched_order,
            [
                "synth-local-a",
                "synth-local-a",
                "synth-local-a",
                "synth-local-b",
                "synth-local-b",
                "synth-local-b",
            ],
        )

        executed_order: list[str] = []

        def fake_runner(_p: str, _i: str, **kw: Any) -> dict[str, Any]:
            executed_order.append(str(kw["drafter_slot_id"]))
            return {
                "status": "ok",
                "agreement_status": "agreed",
                "drafter": {"status": "ok", "latency_ms": 5, "output_tokens": 4},
                "mismatch_checker": {"status": "ok"},
                "gates": {"passed": True},
                "metrics": {"total_latency_ms": 5},
                "rl_trajectory_record": {"reward_signal": 1.0},
            }

        ctx: dict[str, Any] = {
            "local_slot_set": {"synth-local-a", "synth-local-b"},
            "resolved_local_models": discovery["resolved_local_models"],
            "slot_upstream_models": discovery["slot_upstream_models"],
            "models_catalog": {"models": []},
            "backends": {},
            "preferred_secret_backend": None,
            "gate_loop_runner": fake_runner,
            "custom_gate_loop_runner": True,
            "trajectory_log_path": None,
            "catalogs_dir": None,
            "discovery": {"scope": "local"},
            "budget_tracker": None,
            "rotate_checker": False,
            "shared_loop_kwargs": {},
        }
        # Even if passed interleaved, run_scheduled_jobs executes one local model completely first.
        interleaved = [scheduled[0], scheduled[3], scheduled[1], scheduled[4]]
        run_scheduled_jobs(interleaved, ctx=ctx, max_concurrency=4)
        self.assertEqual(
            executed_order, ["synth-local-a", "synth-local-a", "synth-local-b", "synth-local-b"]
        )


class TestCalibrationFloorAliasDedupAndOutcomeProfiles(unittest.TestCase):
    """Verify sample floor, unspecified exclusion, alias dedup, and Eval Lab vs Work Mode."""

    def test_sample_floor_excludes_unspecified_and_deduplicates_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalogs = _write_synth_catalogs(root)
            traces = root / "synth-traces.jsonl"
            db_path = root / "synth-warehouse.sqlite"
            cal_out = root / "synth-cal.json"
            _write_jsonl(
                traces,
                [
                    # n=1 (< min_samples=3) -> must hold weight_delta == 0.0
                    _synth_trace(selected_model_id="synth-slot-a", trial_index=1),
                    # n=3 (>= min_samples=3) -> eligible to calibrate
                    _synth_trace(selected_model_id="synth-slot-b", trial_index=1),
                    _synth_trace(selected_model_id="synth-slot-b", trial_index=2),
                    _synth_trace(selected_model_id="synth-slot-b", trial_index=3),
                    # unspecified slot -> excluded and counted
                    _synth_trace(selected_model_id="", trial_index=1),
                ],
            )
            project_eval_analytics(
                trajectory_input=traces, analytics_db=db_path, catalogs_dir=catalogs
            )
            report = calibrate_income_reach_rewards(
                analytics_db=db_path,
                calibration_out=cal_out,
                catalogs_dir=catalogs,
                harness_id="dev",
            )
            self.assertEqual(report["skipped_unspecified_slots"], 1)
            self.assertNotIn("unspecified", report["slot_calibrations"])
            slot_a = report["slot_calibrations"]["synth-slot-a"]
            self.assertTrue(slot_a["below_min_samples"])
            self.assertEqual(slot_a["weight_delta"], 0.0)
            self.assertEqual(slot_a["calibrated_weight"], slot_a["prior_weight"])
            slot_b = report["slot_calibrations"]["synth-slot-b"]
            self.assertFalse(slot_b["below_min_samples"])

            # Alias deduplication: both x_engagement and x_engagements in one row count ONCE.
            policy = {
                "min_reward": -10.0,
                "max_reward": 100.0,
                "actual_outcome_weights": {"x_engagement_usd": 0.5},
            }
            tier2 = compute_actual_outcome_value(
                [{"slot_id": "synth-slot-a", "x_engagement": 10, "x_engagements": 10}],
                policy,
            )
            self.assertEqual(tier2["actual_outcome_usd"], 5.0)

    def test_dev_eval_lab_vs_prod_custom_outcome_profiles_schema_and_cli(self) -> None:
        # Live catalogs validate against generalized Draft 2020-12 schemas.
        for cat_rel, sch_rel in (
            ("catalogs/harnesses.json", "catalogs/schemas/harnesses.json"),
            ("catalogs/telemetry.json", "catalogs/schemas/telemetry.json"),
            ("catalogs/onboarding_profiles.json", "catalogs/schemas/onboarding_profiles.json"),
        ):
            payload, load_err = load_catalog_payload(Path(cat_rel))
            self.assertIsNone(load_err)
            assert payload is not None
            schema = load_schema(Path(sch_rel))
            self.assertEqual(validate_payload(payload, schema), [])

        # Custom domain-agnostic metric map (zero creator keys) validates against telemetry schema.
        tel_schema = load_schema(Path("catalogs/schemas/telemetry.json"))
        custom_tel = {
            "telemetry": [
                {
                    "telemetry_id": "synth_custom_tel",
                    "trace_level": "minimal",
                    "export_targets": ["stdout"],
                    "alert_on_cost_usd": 0.0,
                    "alert_on_latency_ms": 5000,
                    "redact_pii": True,
                    "income_reach_reward_policy": {
                        "policy_version": "0.2.0",
                        "min_reward": -10.0,
                        "max_reward": 100.0,
                        "max_weight_delta": 0.15,
                        "default_outcome_profile": "off",
                        "potential_proxy_bounds": {
                            "max_reach_proxy": 50.0,
                            "max_conversion_proxy": 0.1,
                            "max_value_usd": 10.0,
                            "latency_budget_ms": 2000,
                        },
                        "outcome_metric_weights": {"synth_tasks_completed": 3.5},
                        "tier_blend_weights": {"potential_weight": 0.4, "actual_weight": 0.6},
                    },
                }
            ]
        }
        self.assertEqual(validate_payload(custom_tel, tel_schema), [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalogs = _write_synth_catalogs(root)
            traces = root / "synth-traces.jsonl"
            db_path = root / "synth-warehouse.sqlite"
            outcomes = root / "synth-outcomes.jsonl"
            cal_out = root / "synth-cal.json"
            _write_jsonl(
                traces,
                [_synth_trace(selected_model_id="synth-slot-a", trial_index=i) for i in (1, 2, 3)],
            )
            _write_jsonl(
                outcomes,
                [
                    {
                        "slot_id": "synth-slot-a",
                        "synth_tickets_closed": 5,
                        "synth_docs_shipped": 3,
                    }
                ],
            )
            project_eval_analytics(
                trajectory_input=traces, analytics_db=db_path, catalogs_dir=catalogs
            )

            # Eval Lab (dev, outcome_profile=off): skips Tier-2 outcomes and renders plain label.
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = eval_sweep_main(
                    [
                        "--calibrate-rewards",
                        "--harness",
                        "dev",
                        "--outcome-profile",
                        "off",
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
            self.assertIn("Outcome profile: off (Eval Lab)", card)
            self.assertIn("Actual outcomes loaded: 0", card)
            self.assertEqual(negative_framing_detector(card), [])

            # Work Mode (prod, custom profile): scores domain-agnostic custom metrics cleanly.
            prod_report = calibrate_income_reach_rewards(
                analytics_db=db_path,
                reach_outcomes=outcomes,
                calibration_out=cal_out,
                catalogs_dir=catalogs,
                harness_id="prod",
                outcome_profile="synth_custom_profile",
            )
            self.assertEqual(prod_report["mode_label"], "Work Mode")
            self.assertEqual(prod_report["outcome_profile"], "synth_custom_profile")
            self.assertEqual(prod_report["outcomes_loaded"], 1)
            rew = prod_report["slot_calibrations"]["synth-slot-a"]["income_reach_reward"]
            self.assertEqual(rew["actual_outcome_usd"], 26.0)
            self.assertEqual(rew["outcome_sources"], ["synth_docs_shipped", "synth_tickets_closed"])
            live_policy = load_income_reach_policy(catalogs_dir=Path("catalogs"))
            self.assertEqual(live_policy["default_outcome_profile"], "off")


class TestNonChatFilterAccessGateAndRoadmapProvenance(unittest.TestCase):
    """Verify declarative non-chat filtering, UPSTREAM_ACCESS_GATE fast-fail, and roadmap."""

    def test_declarative_non_chat_patterns_filter_audio_tts_stt_embed_candidates(self) -> None:
        patterns = load_non_chat_model_patterns(Path("catalogs"))
        self.assertIn("audio", patterns)
        self.assertIn("tts", patterns)
        self.assertIn("embed", patterns)
        self.assertFalse(is_chat_capable_model("synth/voice-tts-v1", catalogs_dir=Path("catalogs")))
        self.assertFalse(is_chat_capable_model("synth/fast-stt-en", catalogs_dir=Path("catalogs")))
        self.assertFalse(
            is_chat_capable_model("synth/text-embed-v3", catalogs_dir=Path("catalogs"))
        )
        self.assertTrue(
            is_chat_capable_model("synth/posttrain-chat-70b", catalogs_dir=Path("catalogs"))
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_synth_catalogs(root)
            cache = root / "ledger" / "provider_models_cache.json"
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "providers": {
                            "synth-prov-alpha|https://alpha.invalid/v1": {
                                "provider": "synth-prov-alpha",
                                "endpoint_url": "https://alpha.invalid/v1",
                                "reachable": True,
                                "discovered_models": [
                                    "synth-up-alpha",
                                    "synth/audio-tts-v1",
                                    "synth/embed-v2",
                                    "synth/chat-candidate-1",
                                ],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            models = {
                "models": [
                    {
                        "model_id": "synth-slot-a",
                        "provider": "synth-prov-alpha",
                        "upstream_model": "synth-up-alpha",
                    }
                ]
            }
            plan = plan_exploration_rotation(
                models,
                ["synth-slot-a"],
                workspace_root=root,
                provider_cache_path=cache,
                explore_state_path=root / "ledger" / "explore_state.json",
                quota_state={},
                now=1000.0,
            )
            picked = [v["upstream_model"] for v in plan["explore_variants"]]
            self.assertEqual(picked, ["synth/chat-candidate-1"])

    def test_terms_gated_http_400_classifies_as_upstream_access_gate_and_short_circuits(
        self,
    ) -> None:
        models = {
            "models": [
                {
                    "model_id": "synth-gated-slot",
                    "provider": "synth-prov-x",
                    "adapter_type": "openai_compatible",
                    "endpoint_url": "https://x.invalid/v1",
                    "upstream_model": "synth/gated-model",
                    "api_path": "/chat/completions",
                    "health_paths": ["/models"],
                    "auth_header": "Authorization",
                    "auth_scheme": "Bearer",
                    "secret_ref": "secret://local_env/workspace/x_key",
                    "fallback_chain": [],
                    "context_window": 32768,
                    "max_output_tokens": 2048,
                    "supports_structured_outputs": True,
                    "supports_tool_calling": True,
                    "supports_vision": False,
                    "reasoning_effort": "low",
                    "cost_per_1m_input": 0.0,
                    "cost_per_1m_output": 0.0,
                    "tier": "balanced",
                    "privacy_tier": "cloud_zero_retention",
                    "rpm_limit": 30,
                    "tpm_limit": 100000,
                    "temperature": 0.0,
                    "top_p": 1.0,
                    "stop_sequences": [],
                    "timeout_seconds": 30,
                    "status": "planned",
                }
            ]
        }
        resolver = EnvSecretResolver(
            env_getter={"MPROVENAI_SECRET_WORKSPACE_X_KEY": "synth-tok"}.get
        )
        calls = 0

        def gated_transport(
            _u: str, _h: Mapping[str, str], _b: bytes, _t: int
        ) -> HttpTransportResponse:
            nonlocal calls
            calls += 1
            return HttpTransportResponse(
                400,
                json.dumps(
                    {
                        "error": {
                            "message": (
                                "The model requires terms acceptance. "
                                "Please have your org admin accept the terms."
                            )
                        }
                    }
                ),
                {},
            )

        rep = run_model_check(
            "synth-gated-slot",
            "Draft.",
            models_catalog=models,
            secret_resolver=resolver,
            http_transport=gated_transport,
        )
        self.assertEqual(calls, 1)
        self.assertEqual(rep["error"]["fault_class"], FAULT_UPSTREAM_ACCESS_GATE)
        self.assertEqual(rep["error"]["failure_id"], "access_gated")

        sc = SlotFaultShortCircuit()
        job = {
            "slot_id": "synth-gated-slot",
            "display_slot_id": "synth-gated-slot[synth/gated-model]",
        }
        tripped = sc.maybe_trip_from_metric(
            job,
            {
                "fault_owner": "drafter",
                "checker_infra": False,
                "fault_class": FAULT_UPSTREAM_ACCESS_GATE,
                "failure_reason": "access_gated",
            },
        )
        self.assertTrue(tripped)
        self.assertTrue(sc.is_tripped(job))

    def test_roadmap_records_pr144_merged_commit_and_keeps_thin_ui_first(self) -> None:
        active, completed, errs = load_roadmap_slices(Path("."))
        self.assertEqual(errs, [])
        by_id = {item["slice_id"]: item for item in completed}
        self.assertEqual(
            by_id["rl-income-reach-reward-loop"]["merged_commit"],
            "d975299359c7753c3c9f461703f8cc7b67aff728",
        )
        selected = select_next_roadmap_slice(Path("."))["selected_slice"]
        self.assertIsInstance(selected, dict)
        assert isinstance(selected, dict)
        self.assertIn(selected["slice_id"], {item["slice_id"] for item in active})


if __name__ == "__main__":
    unittest.main()
