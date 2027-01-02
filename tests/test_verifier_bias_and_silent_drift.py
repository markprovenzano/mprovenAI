"""Unit tests for verifier-bias calibration and silent held-out drift guards."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters.eval_parts.canaries.silent_drift import (
    evaluate_silent_drift,
    sync_benchmark_baseline_and_silent_drift,
)
from adapters.eval_parts.canaries.verifier_bias import (
    calibrate_verifier_bias,
    load_verifier_bias_policy,
)
from adapters.eval_parts.scoring.baseline import (
    build_benchmark_summary,
    load_eval_baseline,
    save_eval_baseline,
)
from adapters.eval_parts.scoring.digest import summarize_sweep_results
from adapters.eval_parts.scoring.scoreboard import format_actionable_scoreboard
from adapters.eval_sweep import main as eval_sweep_main

from mprovenAI.harness.catalog_hygiene import load_catalog_payload, load_roadmap_slices
from mprovenAI.harness.gates import negative_framing_detector
from mprovenAI.harness.runtime_policy import select_next_roadmap_slice
from mprovenAI.harness.validate import load_schema, validate_payload


def _run(slot_id: str, case_id: str, **fields: Any) -> dict[str, Any]:
    agreed = bool(fields["agreed"])
    passed = bool(fields["passed"])
    return {
        "slot_id": slot_id,
        "checker_slot_id": str(fields["checker"]),
        "case_id": case_id,
        "agreement_status": "agreed" if agreed else "disagreement_flagged",
        "benchmark_passed": passed,
        "output_tokens": int(fields["tokens"]),
        "provider": str(fields["provider"]),
        "checker_provider": str(fields["checker_provider"]),
        "split": str(fields.get("split") or "dev"),
        "status": "ok" if agreed and passed else "blocked",
        "latency_ms": 12,
        "estimated_cost_usd": 0.0,
    }


class TestVerifierBiasCalibration(unittest.TestCase):
    """Verify deterministic verbosity, self-preference, swap, and rubber-stamp flags."""

    def test_catalog_policies_validate_and_load(self) -> None:
        schema = load_schema(Path("catalogs/schemas/eval_benchmarks.json"))
        raw, err = load_catalog_payload(Path("catalogs/eval_benchmarks.json"))
        self.assertIsNone(err)
        self.assertIsNotNone(raw)
        self.assertEqual(validate_payload(dict(raw or {}), schema), [])
        policy = load_verifier_bias_policy(raw)
        self.assertGreater(float(policy["max_rubber_stamp_rate"]), 0.0)
        tel_schema = load_schema(Path("catalogs/schemas/telemetry.json"))
        telemetry = json.loads(Path("catalogs/telemetry.json").read_text(encoding="utf-8"))
        self.assertEqual(validate_payload(telemetry, tel_schema), [])

    def test_verbosity_self_preference_swap_and_rubber_stamp_are_flagged(self) -> None:
        runs = [
            _run(
                "synth-slot-a",
                "synth-case-short",
                checker="synth-slot-b",
                agreed=False,
                tokens=8,
                passed=True,
                provider="synth-provider-a",
                checker_provider="synth-provider-b",
            ),
            _run(
                "synth-slot-a",
                "synth-case-long",
                checker="synth-slot-b",
                agreed=True,
                tokens=900,
                passed=False,
                provider="synth-provider-a",
                checker_provider="synth-provider-b",
            ),
            _run(
                "synth-slot-a",
                "synth-case-self",
                checker="synth-slot-a",
                agreed=True,
                tokens=20,
                passed=True,
                provider="synth-provider-a",
                checker_provider="synth-provider-a",
            ),
            _run(
                "synth-slot-b",
                "synth-case-self",
                checker="synth-slot-a",
                agreed=False,
                tokens=20,
                passed=True,
                provider="synth-provider-b",
                checker_provider="synth-provider-a",
            ),
            _run(
                "synth-slot-c",
                "synth-case-cross",
                checker="synth-slot-d",
                agreed=False,
                tokens=18,
                passed=True,
                provider="synth-provider-c",
                checker_provider="synth-provider-d",
            ),
            _run(
                "synth-slot-a",
                "synth-case-swap",
                checker="synth-slot-b",
                agreed=True,
                tokens=22,
                passed=True,
                provider="synth-provider-a",
                checker_provider="synth-provider-b",
            ),
            _run(
                "synth-slot-b",
                "synth-case-swap",
                checker="synth-slot-a",
                agreed=False,
                tokens=22,
                passed=True,
                provider="synth-provider-b",
                checker_provider="synth-provider-a",
            ),
        ]
        bias = calibrate_verifier_bias(runs)
        self.assertGreaterEqual(bias["verbosity_skew"], 0.25)
        self.assertIn("verbosity_skew", bias["findings"])
        self.assertIn("rubber_stamp", bias["findings"])
        self.assertGreaterEqual(bias["rubber_stamp_rate"], 0.15)
        self.assertIn("position_swap", bias["findings"])
        self.assertGreaterEqual(bias["position_swap_flip_rate"], 0.2)
        self.assertEqual(bias["status"], "flagged")
        self.assertTrue(bias["rubber_stamp_checker_ids"])

        clean = [
            _run(
                "synth-slot-a",
                "synth-case-ok",
                checker="synth-slot-b",
                agreed=True,
                tokens=16,
                passed=True,
                provider="synth-provider-a",
                checker_provider="synth-provider-b",
            ),
            _run(
                "synth-slot-b",
                "synth-case-ok",
                checker="synth-slot-a",
                agreed=True,
                tokens=18,
                passed=True,
                provider="synth-provider-b",
                checker_provider="synth-provider-a",
            ),
        ]
        calibrated = calibrate_verifier_bias(clean)
        self.assertEqual(calibrated["status"], "calibrated")
        self.assertEqual(calibrated["findings"], [])

    def test_summarize_and_scoreboard_surface_verifier_bias(self) -> None:
        runs = [
            _run(
                "synth-slot-a",
                "synth-case-long",
                checker="synth-slot-b",
                agreed=True,
                tokens=800,
                passed=False,
                provider="synth-provider-a",
                checker_provider="synth-provider-b",
            )
        ]
        summary = summarize_sweep_results(runs)
        self.assertIn("verifier_bias", summary)
        card = format_actionable_scoreboard({"summary": summary, "runs": runs, "elapsed_ms": 4})
        self.assertIn("Verifier bias:", card)
        self.assertEqual(negative_framing_detector(card), [])

    def test_offline_verifier_bias_cli_reads_recorded_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "synth-runs.json"
            path.write_text(
                json.dumps(
                    {
                        "runs": [
                            _run(
                                "synth-slot-a",
                                "synth-case-ok",
                                checker="synth-slot-b",
                                agreed=True,
                                tokens=12,
                                passed=True,
                                provider="synth-provider-a",
                                checker_provider="synth-provider-b",
                            )
                        ]
                    }
                ),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = eval_sweep_main(["--verifier-bias", "--trajectory-input", str(path), "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["mode"], "verifier_bias_audit")
            self.assertFalse(payload["catalogs_mutated"])
            self.assertIn("verifier_bias", payload)


class TestSilentHeldOutDriftGuard(unittest.TestCase):
    """Verify rolling held-out pass and disagreement drift against isolated baselines."""

    def test_silent_held_out_drop_and_disagreement_rise_are_flagged(self) -> None:
        baseline = {
            "pass_rate": 0.90,
            "held_out_pass_rate": 0.92,
            "held_out_disagreement_rate": 0.08,
            "rolling_held_out_pass_rate": 0.92,
            "rolling_held_out_disagreement_rate": 0.08,
        }
        current = {
            "pass_rate": 0.90,
            "held_out_pass_rate": 0.70,
            "held_out_disagreement_rate": 0.30,
            "rolling_held_out_pass_rate": 0.70,
            "rolling_held_out_disagreement_rate": 0.30,
        }
        drift = evaluate_silent_drift(current, baseline)
        self.assertTrue(drift["silent_drift"])
        self.assertEqual(drift["silent_drift_status"], "silent_drift")
        self.assertTrue(drift["findings"])

        matched = evaluate_silent_drift(baseline, baseline)
        self.assertFalse(matched["silent_drift"])
        self.assertEqual(matched["silent_drift_status"], "matched")

    def test_baseline_sync_uses_isolated_temp_dir(self) -> None:
        runs = [
            {
                "suite_id": "synth-suite",
                "case_id": "synth-held",
                "slot_id": "synth-slot-a",
                "split": "held_out",
                "benchmark_passed": True,
                "agreement_status": "agreed",
                "latency_ms": 10,
                "output_tokens": 8,
            },
            {
                "suite_id": "synth-suite",
                "case_id": "synth-dev",
                "slot_id": "synth-slot-a",
                "split": "dev",
                "benchmark_passed": True,
                "agreement_status": "agreed",
                "latency_ms": 11,
                "output_tokens": 8,
            },
        ]
        summary = build_benchmark_summary(runs, scope="synth")
        self.assertIsNotNone(summary)
        assert summary is not None
        self.assertIn("disagreement_rate", summary)
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "MPROVEN_EVAL_BASELINE_DIR": tmp,
                "MPROVEN_QUOTA_STATE_PATH": str(Path(tmp) / "quota.json"),
                "MPROVEN_ROUTING_FEEDBACK_PATH": str(Path(tmp) / "feedback.json"),
            }
            with patch.dict(os.environ, env, clear=False):
                report: dict[str, Any] = {"benchmark": dict(summary), "scope": "synth"}
                sync_benchmark_baseline_and_silent_drift(report, save=True)
                saved_benchmark = report["benchmark"]
                self.assertIsInstance(saved_benchmark, dict)
                assert isinstance(saved_benchmark, dict)
                saved = load_eval_baseline(saved_benchmark["baseline_path"])
                self.assertIsNotNone(saved)
                drifted = dict(summary)
                drifted["pass_rate"] = summary["pass_rate"]
                drifted["held_out_pass_rate"] = 0.1
                drifted["held_out_disagreement_rate"] = 0.9
                drifted["rolling_held_out_pass_rate"] = 0.1
                drifted["rolling_held_out_disagreement_rate"] = 0.9
                compare_report: dict[str, Any] = {"benchmark": drifted, "scope": "synth"}
                sync_benchmark_baseline_and_silent_drift(compare_report, save=False)
                drifted_benchmark = compare_report["benchmark"]
                self.assertIsInstance(drifted_benchmark, dict)
                assert isinstance(drifted_benchmark, dict)
                self.assertEqual(drifted_benchmark["silent_drift_status"], "silent_drift")
                self.assertTrue(drifted_benchmark["regressions"])
                save_eval_baseline(summary, Path(tmp) / "synth-suite_synth.json")

    def test_roadmap_archives_slice_and_backfills_pr141_commit(self) -> None:
        active, completed, errs = load_roadmap_slices(Path("."))
        self.assertEqual(errs, [])
        active_ids = {item["slice_id"] for item in active}
        completed_by_id = {item["slice_id"]: item for item in completed}
        self.assertNotIn("eval-verifier-bias-and-silent-drift-guards", active_ids)
        archived = completed_by_id["eval-verifier-bias-and-silent-drift-guards"]
        self.assertIsInstance(archived, dict)
        assert isinstance(archived, dict)
        self.assertEqual(archived["pr_ref"], "#142")
        self.assertEqual(archived["status"], "completed")
        self.assertEqual(
            completed_by_id["eval-gate-ratchet-canaries-and-guards"]["merged_commit"],
            "0660bdca04b81cba8d9c6111328f123c87462280",
        )
        selected = select_next_roadmap_slice(Path("."))["selected_slice"]
        self.assertIsInstance(selected, dict)
        assert isinstance(selected, dict)
        self.assertIn(selected["slice_id"], active_ids)


if __name__ == "__main__":
    unittest.main()
