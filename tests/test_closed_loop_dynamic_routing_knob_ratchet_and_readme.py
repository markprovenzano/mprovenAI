"""Synthetic regression tests for closed-loop routing, static-knob ratchet, and README refresh."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters.eval_parts.execution.modality import (
    LIFECYCLE_DEFERRED_MODALITY,
    classify_model_lifecycle_state,
    classify_model_modality,
)
from adapters.model_check_parts.routing import select_slots_with_feedback
from adapters.pipeline_parts.routing import select_pipeline_route
from adapters.quota_parts.admission import TelemetryAdmissionController
from adapters.quota_parts.compute_cloud_scoring import (
    compute_candidate_cloud_score,
    posterior_quality_score,
    smooth_latency_fit,
)
from adapters.quota_parts.compute_cloud_signals import (
    REWARD_CALIBRATION_PATH_ENV,
    load_calibrated_slot_weights,
    merge_empirical_slot_signals,
)

from mprovenAI.harness.code_check_rules.policy_cap_gate import (
    catalog_static_knob_ratchet_check,
    uncataloged_policy_cap_check,
)
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.reflect_readme import (
    STATUS_END_MARKER,
    STATUS_START_MARKER,
    apply_reflection,
    summarize_public_snapshot,
)


def _synth_slot(slot_id: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "model_id": slot_id,
        "provider": "synth-prov-alpha",
        "adapter_type": "openai_compatible",
        "endpoint_url": "https://synth-alpha.invalid/v1",
        "upstream_model": f"synth-org/{slot_id}",
        "secret_ref": "secret://local_env/workspace/synth_key",
        "privacy_tier": "cloud_zero_retention",
        "rpm_limit": 30,
        "timeout_seconds": 30,
        "status": "active",
        "quota_pool_key": f"synth-pool-{slot_id}",
    }
    base.update(overrides)
    return base


def _seed_synth_warehouse(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE dim_models (
                model_sk INTEGER PRIMARY KEY,
                slot_id TEXT,
                upstream_model TEXT,
                is_current INTEGER
            );
            CREATE TABLE fact_trials (
                trial_id INTEGER PRIMARY KEY,
                model_sk INTEGER,
                passed INTEGER,
                output_tokens INTEGER
            );
            CREATE TABLE v_model_behavior_dossier (
                slot_id TEXT,
                upstream_model TEXT,
                canonical_lineage TEXT,
                trial_count INTEGER,
                pass_rate REAL,
                p50_latency_ms REAL,
                warm_p50_ms REAL,
                cold_load_p50_ms REAL
            );
            """
        )
        conn.executemany(
            "INSERT INTO dim_models VALUES (?, ?, ?, 1)",
            [
                (1, "synth-weak-cloud", "synth-org/synth-weak-7b"),
                (2, "synth-strong-cloud", "synth-org/synth-strong-12b"),
                (3, "synth-cold-local", "synth-local-heavy:24b"),
                (4, "synth-fast-peer", "synth-org/synth-peer-8b"),
            ],
        )
        conn.executemany(
            "INSERT INTO fact_trials VALUES (?, ?, 1, ?)",
            [(1, 1, 512), (2, 2, 180), (3, 3, 260), (4, 4, 190)],
        )
        conn.executemany(
            "INSERT INTO v_model_behavior_dossier VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "synth-weak-cloud",
                    "synth-org/synth-weak-7b",
                    "synth-weak-7b",
                    40,
                    0.42,
                    900.0,
                    None,
                    None,
                ),
                (
                    "synth-strong-cloud",
                    "synth-org/synth-strong-12b",
                    "synth-strong-12b",
                    40,
                    0.94,
                    1100.0,
                    None,
                    None,
                ),
                (
                    "synth-cold-local",
                    "synth-local-heavy:24b",
                    "synth-local-heavy-24b",
                    25,
                    0.91,
                    3500.0,
                    3500.0,
                    33500.0,
                ),
                (
                    "synth-fast-peer",
                    "synth-org/synth-peer-8b",
                    "synth-peer-8b",
                    30,
                    0.90,
                    850.0,
                    None,
                    None,
                ),
            ],
        )
        conn.commit()
    finally:
        conn.close()


def _write_synth_calibration(cal_path: Path) -> None:
    payload = {
        "status": "ok",
        "slot_calibrations": {
            "synth-weak-cloud": {
                "slot_id": "synth-weak-cloud",
                "upstream_model": "synth-org/synth-weak-7b",
                "trial_count": 40,
                "below_min_samples": False,
                "pass_rate": 0.42,
                "calibrated_weight": 0.35,
            },
            "synth-strong-cloud": {
                "slot_id": "synth-strong-cloud",
                "upstream_model": "synth-org/synth-strong-12b",
                "trial_count": 40,
                "below_min_samples": False,
                "pass_rate": 0.94,
                "calibrated_weight": 0.78,
            },
            "synth-cold-local": {
                "slot_id": "synth-cold-local",
                "upstream_model": "synth-local-heavy:24b",
                "trial_count": 25,
                "below_min_samples": False,
                "pass_rate": 0.91,
                "calibrated_weight": 0.62,
            },
            "synth-fast-peer": {
                "slot_id": "synth-fast-peer",
                "upstream_model": "synth-org/synth-peer-8b",
                "trial_count": 30,
                "below_min_samples": False,
                "pass_rate": 0.90,
                "calibrated_weight": 0.74,
            },
        },
    }
    cal_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


class TestClosedLoopRoutingKnobRatchetAndReadme(unittest.TestCase):
    """Verify closed-loop routing, static-knob ratchet, live README refresh, and modality."""

    def test_closed_loop_warehouse_and_calibration_guide_drafter_and_checker(self) -> None:
        weak = _synth_slot(
            "synth-weak-cloud",
            provider="synth-prov-a",
            endpoint_url="https://synth-a.invalid/v1",
            upstream_model="synth-org/synth-weak-7b",
        )
        strong = _synth_slot(
            "synth-strong-cloud",
            provider="synth-prov-b",
            endpoint_url="https://synth-b.invalid/v1",
            upstream_model="synth-org/synth-strong-12b",
        )
        cold_local = _synth_slot(
            "synth-cold-local",
            provider="local_gpu",
            adapter_type="ollama",
            endpoint_url="http://127.0.0.1:11434/v1",
            upstream_model="synth-local-heavy:24b",
            secret_ref=None,
            privacy_tier="local_only",
        )
        fast_peer = _synth_slot(
            "synth-fast-peer",
            provider="synth-prov-c",
            endpoint_url="https://synth-c.invalid/v1",
            upstream_model="synth-org/synth-peer-8b",
        )
        models = {"models": [weak, cold_local, fast_peer, strong]}
        by_id = {m["model_id"]: m for m in models["models"]}
        noisy_feedback = {
            "slot_outcomes": {
                "synth-weak-cloud": {
                    "pass_rate": 1.0,
                    "sample_count": 1,
                    "health_status": "healthy",
                },
                "synth-cold-local": {
                    "pass_rate": 0.92,
                    "sample_count": 1,
                    "health_status": "healthy",
                },
                "synth-fast-peer": {
                    "pass_rate": 0.88,
                    "sample_count": 2,
                    "health_status": "healthy",
                },
                "synth-strong-cloud": {
                    "pass_rate": 0.85,
                    "sample_count": 1,
                    "health_status": "healthy",
                },
            }
        }
        self.assertGreater(
            posterior_quality_score(0.94, 40, calibrated_weight=0.78),
            posterior_quality_score(1.0, 1, calibrated_weight=0.35),
        )
        self.assertGreater(smooth_latency_fit(850.0, 5000.0), smooth_latency_fit(33500.0, 5000.0))
        self.assertGreater(
            compute_candidate_cloud_score(
                quality=0.94,
                headroom_ratio=0.9,
                token_efficiency_score=1.0,
                latency_ms=1100.0,
                sla_latency_ms=15000.0,
                sample_count=40,
                calibrated_weight=0.78,
            ),
            compute_candidate_cloud_score(
                quality=0.42,
                headroom_ratio=1.0,
                token_efficiency_score=1.0,
                latency_ms=900.0,
                sla_latency_ms=15000.0,
                sample_count=40,
                calibrated_weight=0.35,
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "eval_warehouse.sqlite"
            cal_path = root / "reward_calibration.json"
            _seed_synth_warehouse(db_path)
            _write_synth_calibration(cal_path)

            self.assertEqual(load_calibrated_slot_weights(), {})
            with patch.dict(os.environ, {REWARD_CALIBRATION_PATH_ENV: str(cal_path)}):
                env_weights = load_calibrated_slot_weights()
            self.assertAlmostEqual(env_weights["synth-strong-cloud"]["calibrated_weight"], 0.78)

            merged = merge_empirical_slot_signals(
                noisy_feedback,
                models_by_id=by_id,
                warehouse_path=db_path,
                calibration_path=cal_path,
            )
            self.assertAlmostEqual(merged["synth-weak-cloud"]["pass_rate"], 0.42)
            self.assertAlmostEqual(merged["synth-strong-cloud"]["calibrated_weight"], 0.78)
            self.assertAlmostEqual(merged["synth-cold-local"]["cold_load_overhead_ms"], 30000.0)

            picked = select_slots_with_feedback(
                models_catalog=models,
                usage_snapshot=None,
                feedback=noisy_feedback,
                loaded_local_models=set(),
                analytics_db_path=db_path,
                calibration_path=cal_path,
            )
            assert picked is not None
            drafter, checker, meta = picked
            self.assertEqual(drafter, "synth-strong-cloud")
            self.assertEqual(checker, "synth-fast-peer")
            self.assertTrue(meta["warehouse_signals_loaded"])
            self.assertTrue(meta["calibrated_weights_loaded"])
            self.assertFalse(meta["catalogs_mutated"])

            harnesses = json.loads(Path("catalogs/harnesses.json").read_text(encoding="utf-8"))
            route = select_pipeline_route(
                models_catalog=models,
                ready_slot_ids=[
                    "synth-weak-cloud",
                    "synth-cold-local",
                    "synth-fast-peer",
                    "synth-strong-cloud",
                ],
                admission=TelemetryAdmissionController(loaded_local_models=set()),
                feedback=noisy_feedback,
                analytics_db_path=db_path,
                calibration_path=cal_path,
                harnesses_catalog=harnesses,
                loaded_local_models=set(),
            )
            self.assertEqual(route["drafter_slot_id"], "synth-strong-cloud")
            self.assertEqual(route["reviewers"][0]["slot_id"], "synth-fast-peer")
            self.assertTrue(route["warehouse_signals_loaded"])
            self.assertTrue(route["calibrated_weights_loaded"])
            self.assertFalse(route["catalogs_mutated"])

            absent_route = select_pipeline_route(
                models_catalog=models,
                ready_slot_ids=["synth-fast-peer", "synth-strong-cloud"],
                admission=TelemetryAdmissionController(),
                feedback=noisy_feedback,
                analytics_db_path=root / "absent.sqlite",
                calibration_path=root / "absent_cal.json",
                harnesses_catalog=harnesses,
            )
            self.assertFalse(absent_route["warehouse_signals_loaded"])
            self.assertFalse(absent_route["calibrated_weights_loaded"])
            self.assertFalse(absent_route["catalogs_mutated"])

    def test_static_knob_ratchet_passes_clean_repo_and_blocks_new_catalog_knobs(self) -> None:
        live_paths = [
            Path("catalogs/resilience.json"),
            Path("catalogs/routers.json"),
            *sorted(Path("catalogs/eval_benchmarks").glob("*.json")),
        ]
        self.assertEqual(catalog_static_knob_ratchet_check(live_paths, base_dir=Path(".")), [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cat_dir = root / "catalogs"
            cat_dir.mkdir(parents=True)
            bad_res = cat_dir / "resilience.json"
            bad_res.write_text(
                json.dumps(
                    {
                        "resilience": [
                            {
                                "policy_id": "synth-policy",
                                "synth_magic_cooldown_seconds": 45,
                                "synth_retry_streak": 3,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            hits = uncataloged_policy_cap_check([bad_res], base_dir=root)
            self.assertTrue(any("synth_magic_cooldown_seconds" in item for item in hits))
            self.assertTrue(any("synth_retry_streak" in item for item in hits))

            safe_res = cat_dir / "resilience.json"
            safe_res.write_text(
                json.dumps(
                    {
                        "resilience": [
                            {
                                "policy_id": "synth-safe-policy",
                                "max_wall_clock_seconds": 600,
                                "max_latency_ms": 120000,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(uncataloged_policy_cap_check([safe_res], base_dir=root), [])

            inflated_policy = {
                "knob_key_suffixes": ["_seconds"],
                "safety_invariant_keys": ["max_wall_clock_seconds"],
                "grandfathered_baseline_count": 1,
                "grandfathered_catalog_keys": {
                    "catalogs/resilience.json": ["alpha_seconds", "beta_seconds"]
                },
            }
            policy_hits = catalog_static_knob_ratchet_check(
                [safe_res], base_dir=root, ratchet_policy=inflated_policy
            )
            self.assertTrue(any("exceeds grandfathered_baseline_count" in h for h in policy_hits))

    def test_reflect_readme_renders_live_public_snapshot_with_affirmative_framing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gates_file = root / "synth_gates.json"
            gates_file.write_text(
                json.dumps(
                    {
                        "gates": [
                            {"check_id": "synth-g1", "status": "active"},
                            {"check_id": "synth-g2", "status": "active"},
                            {"check_id": "synth-g3", "status": "planned"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            snap_file = root / "synth_public_snapshot.json"
            snap_file.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0.0",
                        "release_tag": "v0.1.0",
                        "commit_sha": "abc1234",
                        "ci_surface": {
                            "deterministic_gate_count": 2,
                            "unit_test_count": 701,
                            "coverage_pct": 89.4,
                            "golden_trajectories_passed": 11,
                            "golden_trajectories_total": 11,
                            "gate_ratchet_promotable": 2,
                            "gate_ratchet_total": 2,
                        },
                        "catalog_counts": {"gates": 3},
                        "verified_eval_summary": {"verified_runs_total": 1650},
                    }
                ),
                encoding="utf-8",
            )
            readme_file = root / "README.md"
            readme_file.write_text(
                f"# Synth\n\n{STATUS_START_MARKER}\nstale\n{STATUS_END_MARKER}\n\n## Tail\n",
                encoding="utf-8",
            )
            snap_line = summarize_public_snapshot(snap_file)
            assert snap_line is not None
            self.assertEqual(negative_framing_detector(snap_line), [])
            self.assertTrue(
                apply_reflection(
                    str(gates_file), str(readme_file), "reflect_status", snapshot_path=snap_file
                )
            )
            rendered = readme_file.read_text(encoding="utf-8")
            for token in (
                "v0.1.0",
                "abc1234",
                "2/3 active gates",
                "701 unit tests",
                "89.4% coverage",
                "11/11 golden trajectories",
                "2/2 gate-ratchet canaries promotable",
                "1,650 verified eval runs",
                "## Tail",
            ):
                self.assertIn(token, rendered)
            self.assertEqual(negative_framing_detector(rendered), [])
            self.assertEqual(stateful_drift_detector(rendered), [])

        live_readme = Path("README.md").read_text(encoding="utf-8")
        self.assertNotIn("fe961e3", live_readme)
        self.assertNotIn("480 unit tests", live_readme)
        self.assertEqual(negative_framing_detector(live_readme), [])
        self.assertEqual(stateful_drift_detector(live_readme), [])

    def test_nano_banana_classifies_as_deferred_image_video_modality(self) -> None:
        self.assertEqual(
            classify_model_modality("models/synth-nano-banana-3", "synth-prov"), "image_video"
        )
        state = classify_model_lifecycle_state("models/synth-nano-banana-3", "synth-prov")
        self.assertEqual(state["lifecycle_state"], LIFECYCLE_DEFERRED_MODALITY)
        self.assertEqual(state["modality"], "image_video")
        self.assertEqual(state["required_harness"], "multimodal_media_eval")


if __name__ == "__main__":
    unittest.main()
