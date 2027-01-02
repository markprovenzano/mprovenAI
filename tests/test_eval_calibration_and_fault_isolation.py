"""Slot-fault isolation, single-count sweep jobs, and golden-eval calibration."""

from __future__ import annotations

import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from typing import Any

from adapters.contracts import AdapterTransportError, ModelInvocationRequest
from adapters.eval_parts.scheduling.cases import schedule_sweep_jobs
from adapters.eval_parts.scoring.pareto import calibrate_multi_judge_bias, pareto_frontier
from adapters.eval_parts.scoring.scoreboard import format_actionable_scoreboard
from adapters.eval_sweep import run_eval_sweep, summarize_sweep_results
from adapters.quota_parts.buckets import derive_bucket_key
from adapters.quota_parts.governor import QuotaGovernor
from adapters.quota_parts.integration import execute_governed_http
from adapters.quota_parts.policy import AimdPolicy
from adapters.transport_parts.constants import HttpTransportResponse

from mprovenAI.harness.gates import negative_framing_detector
from mprovenAI.harness.runtime_policy import scan_payload_sensitive_data

_PATTERNS = ("x-ratelimit-remaining-*", "x-ratelimit-reset-*", "retry-after")
_SECRET = "secret://local_env/scope/supersecretkey"
_SLOTS = ("local_a", "cloud_a", "cloud_b")
_SCHEMA_CASE_SPLIT = 4


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        delay = max(0.0, float(seconds))
        self.slept.append(delay)
        self.now += delay


def _policy() -> AimdPolicy:
    return AimdPolicy(1, 0.5, 1, 4, 30, _PATTERNS)


def _request(model_id: str) -> ModelInvocationRequest:
    return ModelInvocationRequest(
        model_id=model_id,
        adapter_type="openai_compatible",
        projected_slice={"phase": "INIT"},
        projected_prompt="{}",
        endpoint_url="https://api.example.test/v1",
        provider="provider-a",
        secret_ref=_SECRET,
        rpm_limit=None,
        tpm_limit=None,
    )


def _discovery() -> dict[str, Any]:
    return {
        "selected_slots": list(_SLOTS),
        "all_ready_slots": list(_SLOTS),
        "all_ready_local_slots": ["local_a"],
        "all_ready_cloud_slots": ["cloud_a", "cloud_b"],
        "explicit_base_slots": [],
    }


def _cases(count: int = 7) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for index in range(count):
        suite = "schema_compliance" if index < _SCHEMA_CASE_SPLIT else "claim_honesty"
        rows.append(
            {
                "case_id": f"case_{index}",
                "suite_id": suite,
                "domain": suite,
                "step_name": f"eval_benchmark_{index}",
                "prompt": "Emit ready.",
                "input_text": "Projected slice.",
                "checker_prompt": "Verify ready.",
                "rubric": {
                    "checks": [{"check_id": "ready_token", "grader": "regex", "pattern": "ready"}]
                },
            }
        )
    return rows


def _benchmark_catalog() -> dict[str, Any]:
    return {
        "suites": [
            {"suite_id": "schema_compliance", "domain": "schema_compliance", "title": "Schema"},
            {"suite_id": "claim_honesty", "domain": "claim_honesty", "title": "Claims"},
        ],
        "cases": _cases(),
    }


class SlotFaultIsolationTests(unittest.TestCase):
    def test_slot_cooldown_stays_off_sibling_and_429_stays_shared(self) -> None:
        clock = _Clock()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "quota_state.json"
            governor = QuotaGovernor(_policy(), state_path=path, clock=clock, sleeper=clock.sleep)
            bucket = derive_bucket_key(
                provider="provider-a",
                endpoint_url="https://api.example.test/v1",
                secret_ref=_SECRET,
                quota_bucket_key=None,
            )
            for _ in range(3):
                governor.acquire(bucket, rpm_limit=None, tpm_limit=None, slot_id="slot-b")
                governor.record_success(
                    bucket, {"quota_source": "catalog_fallback"}, rpm_limit=None, tpm_limit=None
                )
                governor.release(bucket)
            grown = next(item["concurrency"] for item in governor.status()["buckets"])
            self.assertGreater(grown, 1)

            def unavailable() -> HttpTransportResponse:
                raise AdapterTransportError(
                    "slot unavailable", failure_id="model_unavailable", status_code=503
                )

            with self.assertRaises(AdapterTransportError):
                execute_governed_http(_request("slot-a"), unavailable, governor=governor)
            after_fault = governor.status()
            shared = after_fault["buckets"][0]
            self.assertEqual(shared["concurrency"], grown)
            self.assertEqual(shared["cooldown_seconds"], 0)
            self.assertEqual(shared["pressure_count"], 0)
            self.assertTrue(
                any(item["cooldown_seconds"] > 0 for item in after_fault["slot_cooldowns"])
            )
            text = path.read_text(encoding="utf-8")
            self.assertIn("slot-a", text)
            self.assertNotIn("supersecretkey", text)
            self.assertEqual(scan_payload_sensitive_data(json.loads(text)), [])

            reloaded = QuotaGovernor(_policy(), state_path=path, clock=clock, sleeper=clock.sleep)
            before = len(clock.slept)
            reloaded.acquire(bucket, rpm_limit=None, tpm_limit=None, slot_id="slot-b")
            reloaded.release(bucket)
            self.assertEqual(len(clock.slept), before)
            reloaded.acquire(bucket, rpm_limit=None, tpm_limit=None, slot_id="slot-a")
            reloaded.release(bucket)
            self.assertGreater(len(clock.slept), before)

            def limited() -> HttpTransportResponse:
                return HttpTransportResponse(429, "{}", {"Retry-After": "8"}, 4)

            execute_governed_http(_request("slot-b"), limited, governor=reloaded)
            pressured = reloaded.status()["buckets"][0]
            self.assertLess(pressured["concurrency"], grown)
            self.assertGreater(pressured["cooldown_seconds"], 0)
            slept = len(clock.slept)
            reloaded.acquire(bucket, rpm_limit=None, tpm_limit=None, slot_id="slot-a")
            reloaded.release(bucket)
            self.assertGreater(len(clock.slept), slept)

    def test_provider_timeout_leaves_sibling_slot_unthrottled(self) -> None:
        clock = _Clock()
        with tempfile.TemporaryDirectory() as tmp:
            governor = QuotaGovernor(
                _policy(),
                state_path=Path(tmp) / "quota_state.json",
                clock=clock,
                sleeper=clock.sleep,
            )
            bucket = derive_bucket_key(
                provider="provider-a",
                endpoint_url="https://api.example.test/v1",
                secret_ref=_SECRET,
                quota_bucket_key=None,
            )

            def slow() -> HttpTransportResponse:
                raise TimeoutError

            with self.assertRaises(TimeoutError):
                execute_governed_http(_request("slot-a"), slow, governor=governor)
            before = len(clock.slept)
            governor.acquire(bucket, rpm_limit=None, tpm_limit=None, slot_id="slot-b")
            governor.release(bucket)
            self.assertEqual(len(clock.slept), before)
            self.assertGreater(governor.status()["slot_cooldowns"][0]["cooldown_seconds"], 0)


class SweepJobCountTests(unittest.TestCase):
    def test_rotate_checker_schedules_each_slot_case_once(self) -> None:
        jobs = schedule_sweep_jobs(
            _discovery(),
            _cases(),
            passes=1,
            checker_slot_id=None,
            rotate_checker=True,
        )
        counts = Counter(str(job["slot_id"]) for job in jobs)
        self.assertEqual(len(jobs), 21)
        self.assertEqual(dict(counts), dict.fromkeys(_SLOTS, 7))
        self.assertTrue(all(job["tested_role"] == "drafter" for job in jobs))

    def test_checker_infra_is_excluded_from_reward_and_repeat_checkers(self) -> None:
        calls: list[tuple[str, str]] = []

        def fake_doctor(*_args: object, **_kwargs: object) -> dict[str, Any]:
            return {
                "status": "ready",
                "ready_local_slots": ["local_a"],
                "ready_cloud_slots": ["cloud_a", "cloud_b"],
                "slot_diagnostics": [],
                "usage_snapshot": {"models": []},
            }

        def fake_loop(_prompt: str, _input: str, **kw: Any) -> dict[str, Any]:
            drafter, checker = str(kw["drafter_slot_id"]), str(kw["checker_slot_id"])
            calls.append((drafter, checker))
            latency = {"local_a": 50, "cloud_a": 200, "cloud_b": 40}[drafter]
            cost = {"local_a": 0.0, "cloud_a": 0.05, "cloud_b": 0.2}[drafter]
            drafter_part = {
                "status": "ok",
                "latency_ms": latency,
                "output_text": "ready",
                "output_tokens": 12,
                "estimated_cost_usd": cost,
            }
            if checker == "local_a":
                return {
                    "status": "blocked",
                    "agreement_status": "blocked",
                    "drafter": drafter_part,
                    "mismatch_checker": {
                        "status": "error",
                        "error": {"failure_id": "model_unavailable", "status_code": 503},
                    },
                    "gates": {"passed": True},
                    "metrics": {"estimated_cost_usd": cost},
                    "rl_trajectory_record": {"reward_signal": -1.0},
                }
            return {
                "status": "ok",
                "agreement_status": "agreed",
                "drafter": drafter_part,
                "mismatch_checker": {"status": "ok", "parsed_json": {"verdict": "approved"}},
                "gates": {"passed": True},
                "metrics": {"estimated_cost_usd": cost},
                "rl_trajectory_record": {"reward_signal": 1.0},
            }

        report = run_eval_sweep(
            benchmark=True,
            rotate_checker=True,
            passes=1,
            max_concurrency=1,
            explicit_slots=list(_SLOTS),
            models_catalog={"models": [{"model_id": slot} for slot in _SLOTS]},
            secrets_catalog={"adapters": []},
            benchmarks_catalog=_benchmark_catalog(),
            doctor_runner=fake_doctor,
            gate_loop_runner=fake_loop,
        )
        counts = Counter(run["slot_id"] for run in report["runs"])
        self.assertEqual(dict(counts), dict.fromkeys(_SLOTS, 7))
        self.assertEqual(sum(checker == "local_a" for _drafter, checker in calls), 2)
        cloud_b = report["summary"]["by_slot"]["cloud_b"]
        self.assertEqual(cloud_b["pass_rate"], 1.0)
        self.assertEqual(cloud_b["avg_reward"], 1.0)
        self.assertEqual(report["benchmark"]["pass_rate"], 1.0)
        self.assertEqual(
            report["routing_feedback"]["domain_scores"]["cloud_b"]["schema_compliance"][
                "pass_rate"
            ],
            1.0,
        )
        self.assertEqual(
            report["routing_feedback"]["pareto_frontier"],
            ["cloud_b", "local_a"],
        )
        self.assertNotIn("cloud_a", report["routing_feedback"]["pareto_frontier"])


class CalibrationScoreboardTests(unittest.TestCase):
    def test_pareto_bias_and_case_review_lines(self) -> None:
        rows = [
            _run("alpha", "case_ok", passed=True, tokens=40, agreement="agreed", checker="c1"),
            _run("alpha", "case_ok", passed=True, tokens=40, agreement="agreed", checker="c1"),
            _run(
                "beta",
                "case_slow",
                passed=True,
                tokens=40,
                agreement="agreed",
                checker="c1",
                latency=500,
                cost=1,
            ),
            _run(
                "beta",
                "case_slow",
                passed=False,
                tokens=40,
                agreement="blocked",
                checker="c1",
                latency=500,
                cost=1,
            ),
            _run(
                "gamma",
                "case_fast",
                passed=True,
                tokens=40,
                agreement="agreed",
                checker="c2",
                latency=80,
                cost=0.2,
            ),
            _run(
                "gamma",
                "case_fast",
                passed=True,
                tokens=40,
                agreement="agreed",
                checker="c2",
                latency=80,
                cost=0.2,
            ),
        ]
        summary = summarize_sweep_results(rows)
        self.assertEqual(summary["pareto_frontier"], ["alpha", "gamma"])
        self.assertNotIn("beta", summary["pareto_frontier"])
        self.assertTrue(summary["by_slot"]["alpha"]["on_pareto_frontier"])
        self.assertFalse(summary["by_slot"]["beta"]["on_pareto_frontier"])
        dominated = pareto_frontier(
            [
                {
                    "slot_id": "alpha",
                    "pass_rate": 1,
                    "median_latency_ms": 100,
                    "estimated_cost_usd": 0.01,
                },
                {
                    "slot_id": "beta",
                    "pass_rate": 0.5,
                    "median_latency_ms": 500,
                    "estimated_cost_usd": 1,
                },
            ]
        )
        self.assertEqual(dominated, ["alpha"])

        bias = calibrate_multi_judge_bias(
            [
                _run(
                    "alpha",
                    "case_short",
                    passed=True,
                    tokens=8,
                    agreement="disagreement_flagged",
                    checker="c_low",
                ),
                _run(
                    "alpha",
                    "case_long",
                    passed=False,
                    tokens=900,
                    agreement="agreed",
                    checker="c_high",
                ),
                _run(
                    "beta", "case_a", passed=True, tokens=20, agreement="agreed", checker="c_high"
                ),
                _run(
                    "beta", "case_a", passed=True, tokens=20, agreement="blocked", checker="c_low"
                ),
            ]
        )
        self.assertTrue(bias["verbosity_bias"])
        self.assertTrue(bias["checker_skew"])
        self.assertTrue(bias["positional_bias"])

        review_runs = [
            _run("alpha", "case_rubric", passed=False, tokens=30, agreement="agreed", checker="c1"),
            _run(
                "alpha",
                "case_split",
                passed=True,
                tokens=30,
                agreement="disagreement_flagged",
                checker="c2",
            ),
            _run(
                "alpha",
                "case_infra",
                passed=True,
                tokens=30,
                agreement="blocked",
                checker="c3",
                checker_infra=True,
                reward=None,
            ),
            _run("alpha", "case_pass_a", passed=True, tokens=30, agreement="agreed", checker="c1"),
            _run("alpha", "case_pass_b", passed=True, tokens=30, agreement="agreed", checker="c1"),
        ]
        card = format_actionable_scoreboard(
            {"elapsed_ms": 12, "runs": review_runs, "summary": summarize_sweep_results(review_runs)}
        )
        self.assertIn("case_rubric rubric", card)
        self.assertIn("case_split checker disagreement", card)
        self.assertNotIn("case_infra", card)
        self.assertIn("Pareto frontier:", card)
        self.assertEqual(negative_framing_detector(card), [])

        rewarded = [
            _run(
                "slot_s",
                f"case_{index}",
                passed=True,
                tokens=10,
                agreement="agreed",
                checker="c1",
                reward=1.0,
            )
            for index in range(5)
        ]
        rewarded.extend(
            _run(
                "slot_s",
                f"case_{index}",
                passed=True,
                tokens=10,
                agreement="blocked",
                checker="c_down",
                checker_infra=True,
                reward=-1.0,
                fault_owner="checker",
            )
            for index in range(5, 7)
        )
        stats = summarize_sweep_results(rewarded)["by_slot"]["slot_s"]
        self.assertEqual((stats["runs"], stats["pass_rate"], stats["avg_reward"]), (7, 1.0, 1.0))


def _run(slot: str, case_id: str, **opts: Any) -> dict[str, Any]:
    agreement = str(opts.get("agreement", "agreed"))
    return {
        "slot_id": slot,
        "case_id": case_id,
        "status": "ok" if agreement == "agreed" else "blocked",
        "agreement_status": agreement,
        "benchmark_passed": bool(opts.get("passed", True)),
        "domain": "schema_compliance",
        "suite_id": "schema_compliance",
        "verdict_valid": agreement == "agreed",
        "fault_owner": opts.get("fault_owner"),
        "checker_infra": bool(opts.get("checker_infra", False)),
        "checker_slot_id": str(opts.get("checker", "")),
        "latency_ms": int(opts.get("latency", 100)),
        "input_tokens": 10,
        "output_tokens": int(opts.get("tokens", 0)),
        "estimated_cost_usd": float(opts.get("cost", 0.01)),
        "reward_signal": opts.get("reward", 1.0),
        "rate_limited": False,
        "billing_required": False,
    }


if __name__ == "__main__":
    unittest.main()
