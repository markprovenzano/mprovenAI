"""Synthetic regression tests for PR #154 runtime unittest isolation and eval fixes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from adapters.analytics_parts.project import project_eval_analytics
from adapters.eval_parts.execution.modality import classify_model_modality
from adapters.eval_parts.scoring.digest import summarize_sweep_results
from adapters.eval_parts.scoring.public_snapshot import (
    _discover_unit_test_count,
    build_public_snapshot,
)


class TestRuntimeUnittestIsolation(unittest.TestCase):
    """Fix 1: runtime adapter imports keep unittest out of sys.modules."""

    def test_fresh_subprocess_runtime_imports_leave_unittest_unloaded(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONPATH"] = os.pathsep.join([str(repo_root / "src"), str(repo_root)])
        script = (
            "import sys\n"
            "import adapters.cli\n"
            "import adapters.eval_sweep\n"
            "import adapters.model_check\n"
            "import adapters.onboarding\n"
            "assert 'unittest' not in sys.modules, 'unittest leaked into runtime sys.modules'\n"
            "print('runtime_isolation_ok')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(repo_root),
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr!r} stdout={proc.stdout!r}")
        self.assertIn("runtime_isolation_ok", proc.stdout)

    def test_ast_unit_test_counter_counts_class_test_methods_deterministically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests_dir = root / "tests"
            tests_dir.mkdir(parents=True, exist_ok=True)
            (tests_dir / "test_alpha.py").write_text(
                "class TestSynth:\n"
                "    def helper(self):\n"
                "        pass\n"
                "    def test_one(self):\n"
                "        pass\n"
                "    async def test_two(self):\n"
                "        pass\n"
                "def test_top_level_ignored():\n"
                "    pass\n",
                encoding="utf-8",
            )
            (tests_dir / "helper_non_test.py").write_text(
                "class NotCounted:\n    def test_ignored(self):\n        pass\n",
                encoding="utf-8",
            )
            self.assertEqual(_discover_unit_test_count(root), 2)


class TestMetadataFirstModalityWithoutMaskingPatterns(unittest.TestCase):
    """Fix 2: specialized metadata wins while generic chat fields allow pattern fallbacks."""

    def test_specialized_metadata_catches_brand_named_non_chat_models(self) -> None:
        self.assertEqual(
            classify_model_modality(
                "synth/brand-x-v1",
                model_metadata={"architecture": {"modality": "text->audio"}},
            ),
            "audio_tts",
        )
        self.assertEqual(
            classify_model_modality(
                "synth/brand-x-v1",
                model_metadata={"supported_generation_methods": ["embedContent"]},
            ),
            "embeddings",
        )
        self.assertEqual(
            classify_model_modality(
                "synth/brand-x-v1",
                model_metadata={
                    "supported_generation_methods": ["generateContent"],
                    "output_modalities": ["audio"],
                },
            ),
            "audio_tts",
        )

    def test_generic_chat_metadata_does_not_mask_specialized_model_patterns(self) -> None:
        self.assertEqual(
            classify_model_modality(
                "synth/model-preview-tts",
                model_metadata={"supported_generation_methods": ["generateContent"]},
            ),
            "audio_tts",
        )
        self.assertEqual(
            classify_model_modality(
                "synth/model:batch",
                model_metadata={"modality": "text->text"},
            ),
            "batch_endpoint",
        )
        self.assertEqual(
            classify_model_modality(
                "synth/model-native-audio",
                model_metadata={"supported_generation_methods": ["generateContent"]},
            ),
            "audio_tts",
        )
        self.assertEqual(
            classify_model_modality(
                "synth/chat-general-v1",
                model_metadata={"supported_generation_methods": ["generateContent"]},
            ),
            "chat",
        )


class TestPublicSnapshotCumulativeWarehouseRead(unittest.TestCase):
    """Fix 3: cumulative warehouse metrics take precedence over single-scope routing feedback."""

    def test_warehouse_populates_both_cloud_and_local_pass_rates_over_cloud_only_feedback(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger_dir = root / "ledger"
            analytics_dir = ledger_dir / "analytics"
            analytics_dir.mkdir(parents=True, exist_ok=True)
            traces_src = root / "seed_traces.jsonl"
            records = [
                {
                    "selected_model_id": "local_synth_gpu",
                    "provider": "local_gpu",
                    "upstream_model": "synth/local-v1",
                    "status": "reviewed",
                    "passed": True,
                    "latency_ms": 400,
                    "estimated_cost_usd": 0.0,
                    "timestamp_utc": "2026-12-25T00:00:01Z",
                    "checker_evaluation": {"agreement_status": "agreed"},
                },
                {
                    "selected_model_id": "local_synth_gpu",
                    "provider": "local_gpu",
                    "upstream_model": "synth/local-v1",
                    "status": "blocked",
                    "passed": False,
                    "latency_ms": 300,
                    "estimated_cost_usd": 0.0,
                    "timestamp_utc": "2026-12-25T00:00:02Z",
                    "checker_evaluation": {"agreement_status": "disagreement_flagged"},
                },
                {
                    "selected_model_id": "cloud_synth_fast",
                    "provider": "synth_cloud",
                    "upstream_model": "synth/cloud-v1",
                    "status": "reviewed",
                    "passed": True,
                    "latency_ms": 200,
                    "estimated_cost_usd": 0.002,
                    "timestamp_utc": "2026-12-25T00:00:03Z",
                    "checker_evaluation": {"agreement_status": "agreed"},
                },
                {
                    "selected_model_id": "cloud_synth_fast",
                    "provider": "synth_cloud",
                    "upstream_model": "synth/cloud-v1",
                    "status": "reviewed",
                    "passed": True,
                    "latency_ms": 0,
                    "estimated_cost_usd": 0.001,
                    "timestamp_utc": "2026-12-25T00:00:04Z",
                    "checker_evaluation": {"agreement_status": "agreed"},
                },
                {
                    "selected_model_id": "cloud_synth_fast",
                    "provider": "synth_cloud",
                    "upstream_model": "synth/cloud-v1",
                    "status": "blocked",
                    "passed": False,
                    "latency_ms": 0,
                    "estimated_cost_usd": 0.0,
                    "failure_ids": ["rate_limit_exceeded"],
                    "timestamp_utc": "2026-12-25T00:00:05Z",
                },
            ]
            traces_src.write_text(
                "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
            )
            db_path = analytics_dir / "eval_warehouse.sqlite"
            project_eval_analytics(trajectory_input=traces_src, analytics_db=db_path)
            # Cloud-only routing_feedback.json (simulating a recent single-scope cloud sweep).
            (ledger_dir / "routing_feedback.json").write_text(
                json.dumps(
                    {
                        "observed_usage": {"total_requests": 1},
                        "slot_outcomes": {
                            "cloud_synth_fast": {
                                "sample_count": 1,
                                "pass_rate": 0.25,
                                "verdict_compliance_rate": 0.5,
                                "median_latency_ms": 999.0,
                                "rate_limit_hits": 0,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            snapshot = build_public_snapshot(
                workspace_root=Path("."),
                ledger_dir=ledger_dir,
                commit_sha="3e2caf9",
                unit_test_count=10,
                generated_at_utc="2026-12-26T00:00:00Z",
            )
            summary = snapshot["verified_eval_summary"]
            self.assertFalse(summary["catalogs_mutated"])
            self.assertEqual(summary["verified_runs_total"], 5)
            self.assertEqual(summary["http_429_count"], 1)
            self.assertEqual(summary["cloud_pass_rate"], 1.0)
            self.assertEqual(summary["local_pass_rate"], 0.5)
            self.assertEqual(summary["median_latency_ms"], 300.0)
            self.assertEqual(summary["audit_verdict_compliance_rate"], 1.0)


class TestColdLoadPassingLatencyFallback(unittest.TestCase):
    """Fix 4: steady warm passing wins; cold passing acts as fallback; 0ms stays None."""

    @staticmethod
    def _run(
        *,
        slot_id: str,
        latency_ms: int,
        passed: bool,
        local_cold_load: bool,
        local_load_state: str,
    ) -> dict[str, Any]:
        return {
            "slot_id": slot_id,
            "status": "ok" if passed else "blocked",
            "agreement_status": "agreed" if passed else "disagreement_flagged",
            "verdict_valid": True,
            "latency_ms": latency_ms,
            "local_cold_load": local_cold_load,
            "local_load_state": local_load_state,
            "reward_signal": 1.0 if passed else -0.5,
        }

    def test_warm_wins_cold_falls_back_and_zero_ms_stays_none(self) -> None:
        runs = [
            # (a) Warm passing wins over cold passing.
            self._run(
                slot_id="local_synth_warm",
                latency_ms=35000,
                passed=True,
                local_cold_load=True,
                local_load_state="cold_load",
            ),
            self._run(
                slot_id="local_synth_warm",
                latency_ms=180,
                passed=True,
                local_cold_load=False,
                local_load_state="preloaded_warm",
            ),
            # (b) Cold passing populates median_latency_ms when warm run fails.
            self._run(
                slot_id="local_synth_cold_only",
                latency_ms=28000,
                passed=True,
                local_cold_load=True,
                local_load_state="cold_load",
            ),
            self._run(
                slot_id="local_synth_cold_only",
                latency_ms=250,
                passed=False,
                local_cold_load=False,
                local_load_state="preloaded_warm",
            ),
            # (c) 0ms passing runs still yield median_latency_ms = None.
            self._run(
                slot_id="local_synth_zero",
                latency_ms=0,
                passed=True,
                local_cold_load=True,
                local_load_state="cold_load",
            ),
            self._run(
                slot_id="local_synth_zero",
                latency_ms=0,
                passed=True,
                local_cold_load=False,
                local_load_state="preloaded_warm",
            ),
        ]
        by_slot = summarize_sweep_results(runs)["by_slot"]
        self.assertEqual(by_slot["local_synth_warm"]["median_latency_ms"], 180.0)
        self.assertEqual(by_slot["local_synth_cold_only"]["median_latency_ms"], 28000.0)
        self.assertIsNone(by_slot["local_synth_zero"]["median_latency_ms"])


if __name__ == "__main__":
    unittest.main()
