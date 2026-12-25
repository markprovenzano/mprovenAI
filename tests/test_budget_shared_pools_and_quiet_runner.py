"""Unit tests for cycle budget/halt guardrails, shared provider pools, and quiet checks."""

from __future__ import annotations

import io
import json
import subprocess
import tempfile
import threading
import unittest
from collections.abc import Mapping, Sequence
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from adapters.budget import (
    CycleBudgetConfig,
    CycleBudgetTracker,
    format_budget_summary_lines,
    resolve_cycle_budget,
)
from adapters.dogfood_parts.cli import format_dogfood_summary
from adapters.dogfood_parts.loop import run_dogfood_builder_loop
from adapters.eval_parts.runner import run_eval_sweep
from adapters.eval_parts.scoreboard import format_actionable_scoreboard
from adapters.model_check_parts.gate_loop import run_drafter_checker_gate_loop
from adapters.model_check_parts.reports import format_model_check_summary
from adapters.model_check_parts.routing_signals import cooled_slot_ids
from adapters.quota import format_quota_governor_lines
from adapters.quota_parts.buckets import derive_bucket_key, derive_pool_key
from adapters.quota_parts.governor import QuotaGovernor
from adapters.quota_parts.headers import parse_quota_headers
from adapters.quota_parts.policy import AimdPolicy
from scripts import quiet_checks

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import select_next_roadmap_slice

_PATTERNS = ("x-ratelimit-limit-*", "x-ratelimit-remaining-*", "x-ratelimit-reset-*", "retry-after")


class _ManualClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        delay = max(0.0, float(seconds))
        self.slept.append(delay)
        self.now += delay


def _policy() -> AimdPolicy:
    return AimdPolicy(1, 0.5, 1, 4, 30, _PATTERNS)


def _sample_models() -> dict[str, Any]:
    return {
        "models": [
            {
                "model_id": "slot_alpha",
                "provider": "nvidia_nim",
                "adapter_type": "openai_compatible",
                "endpoint_url": "https://integrate.api.nvidia.com/v1",
                "upstream_model": "model-a",
                "fallback_chain": [],
                "context_window": 32000,
                "max_output_tokens": 2048,
                "supports_structured_outputs": True,
                "supports_tool_calling": True,
                "supports_vision": False,
                "reasoning_effort": "none",
                "cost_per_1m_input": 1.0,
                "cost_per_1m_output": 2.0,
                "tier": "balanced",
                "privacy_tier": "cloud_zero_retention",
                "rpm_limit": 40,
                "tpm_limit": 200000,
                "quota_pool_key": "nvidia_nim:shared_account",
                "temperature": 0.0,
                "top_p": 1.0,
                "stop_sequences": [],
                "timeout_seconds": 60,
                "secret_ref": None,
                "delegation_tier": "standard_balanced",
                "status": "active",
            }
        ]
    }


class CycleBudgetGuardrailsTests(unittest.TestCase):
    def test_catalog_resolution_and_all_halt_conditions(self) -> None:
        cfg = resolve_cycle_budget(harness_id="dev")
        self.assertEqual(cfg.policy_id, "eval_cycle_budget_guardrails")
        self.assertEqual(cfg.max_total_tokens, 250000)
        self.assertEqual(cfg.max_cost_usd, 5.0)
        self.assertEqual(cfg.max_iterations, 25)

        clock = _ManualClock(10.0)
        tok_tracker = CycleBudgetTracker(CycleBudgetConfig(max_total_tokens=100), clock=clock)
        self.assertTrue(tok_tracker.check_before_call().allowed)
        res = tok_tracker.record_call(tokens=120, cost_usd=0.0, latency_ms=50, succeeded=True)
        self.assertFalse(res.allowed)
        self.assertEqual(res.halt_reason, "token_budget_reached")

        cost_tracker = CycleBudgetTracker(CycleBudgetConfig(max_cost_usd=0.05), clock=clock)
        res_cost = cost_tracker.record_call(tokens=10, cost_usd=0.06, latency_ms=20, succeeded=True)
        self.assertEqual(res_cost.halt_reason, "cost_budget_reached")

        wall_tracker = CycleBudgetTracker(
            CycleBudgetConfig(max_wall_clock_seconds=5.0), clock=clock
        )
        clock.now += 6.0
        self.assertEqual(wall_tracker.check_before_call().halt_reason, "wall_clock_cap_reached")

        lat_tracker = CycleBudgetTracker(CycleBudgetConfig(max_latency_ms=500), clock=clock)
        self.assertEqual(
            lat_tracker.record_call(latency_ms=650, succeeded=True).halt_reason,
            "latency_cap_reached",
        )

        fail_tracker = CycleBudgetTracker(
            CycleBudgetConfig(halt_on_consecutive_failures=2), clock=clock
        )
        self.assertTrue(fail_tracker.record_call(succeeded=False).allowed)
        self.assertEqual(
            fail_tracker.record_call(succeeded=False).halt_reason,
            "consecutive_failure_cap_reached",
        )

        retry_tracker = CycleBudgetTracker(CycleBudgetConfig(max_retries=1), clock=clock)
        retry_tracker.record_call(succeeded=False, is_retry=True)
        self.assertEqual(
            retry_tracker.check_before_call(is_retry=True).halt_reason, "retry_cap_reached"
        )
        lines = "\n".join(format_budget_summary_lines(retry_tracker.snapshot()))
        self.assertIn("HALTED (retry_cap_reached)", lines)

    def test_eval_sweep_halts_cleanly_and_emits_structured_trace(self) -> None:
        calls = 0

        def stub_gate_loop(_prompt: str, _inp: str, **_kw: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            return {
                "status": "ok",
                "agreement_status": "agreed",
                "drafter": {
                    "status": "ok",
                    "model_id": "slot_alpha",
                    "input_tokens": 60,
                    "output_tokens": 50,
                    "latency_ms": 120,
                    "estimated_cost_usd": 0.01,
                },
                "mismatch_checker": {
                    "status": "ok",
                    "model_id": "slot_alpha",
                    "parsed_json": {
                        "verdict": "approved",
                        "mismatches": [],
                        "unverified_claims": [],
                        "scope_violations": [],
                        "blocking_gate_ids": [],
                        "confidence": 0.95,
                        "plain_english_summary": "Draft verified cleanly.",
                    },
                },
                "gates": {"passed": True, "hit_count": 0, "hits": [], "failure_ids": []},
                "metrics": {"total_latency_ms": 120, "input_tokens": 60, "output_tokens": 50},
                "rl_trajectory_record": None,
            }

        def stub_doctor(*_args: Any, **_kw: Any) -> dict[str, Any]:
            return {
                "status": "ready",
                "ready_local_slots": [],
                "ready_cloud_slots": ["slot_alpha"],
                "paused_slots": [],
                "slot_diagnostics": [],
                "usage_snapshot": None,
            }

        with tempfile.TemporaryDirectory() as tmp:
            trace_path = Path(tmp) / "eval_traces.jsonl"
            report = run_eval_sweep(
                scope="cloud",
                passes=4,
                max_concurrency=1,
                max_cases=1,
                models_catalog=_sample_models(),
                secrets_catalog={"adapters": []},
                doctor_runner=stub_doctor,
                gate_loop_runner=stub_gate_loop,
                trajectory_log_path=trace_path,
                budget_config={"max_total_tokens": 100},
            )
            self.assertTrue(report["halted"])
            self.assertEqual(report["status"], "halted")
            self.assertEqual(report["halt_reason"], "token_budget_reached")
            self.assertEqual(calls, 1)
            self.assertGreaterEqual(report["budget_guardrails"]["skipped_items"], 1)
            self.assertFalse(report["catalogs_mutated"])
            lines = [json.loads(ln) for ln in trace_path.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(any(row.get("budget_halt", {}).get("halted") for row in lines))
            card = format_actionable_scoreboard(report)
            self.assertIn("Budget guardrails: HALTED (token_budget_reached)", card)

    def test_gate_loop_and_dogfood_halt_preserve_workspace_without_mutation(self) -> None:
        pre_halted = CycleBudgetTracker(CycleBudgetConfig(max_total_tokens=10))
        pre_halted.record_call(tokens=20, succeeded=True)
        gate_rep = run_drafter_checker_gate_loop(
            "Check budget halt",
            "input",
            drafter_slot_id="slot_alpha",
            checker_slot_id="slot_alpha",
            models_catalog=_sample_models(),
            secrets_catalog={"adapters": []},
            budget_tracker=pre_halted,
        )
        self.assertTrue(gate_rep["halted"])
        self.assertEqual(gate_rep["halt_reason"], "token_budget_reached")
        self.assertEqual(gate_rep["rl_trajectory_record"]["budget_halt"]["halted"], True)
        self.assertIn("Budget guardrails: HALTED", format_model_check_summary(gate_rep))

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            target = ws / "notes.txt"
            target.write_text("original\n", encoding="utf-8")

            def spendy_drafter(_ctx: Mapping[str, Any]) -> dict[str, Any]:
                return {
                    "plan": "update notes",
                    "patches": [{"path": "notes.txt", "action": "write", "content": "mutated\n"}],
                    "input_tokens": 500,
                    "output_tokens": 500,
                    "estimated_cost_usd": 0.25,
                    "latency_ms": 100,
                }

            dogfood_res = run_dogfood_builder_loop(
                "Update notes.txt",
                ws,
                drafter_callback=spendy_drafter,
                target_files=("notes.txt",),
                budget_config={"max_cost_usd": 0.10},
                trajectory_log_path=ws / "dogfood_traces.jsonl",
            )
            self.assertEqual(dogfood_res["status"], "halted")
            self.assertTrue(dogfood_res["halted"])
            self.assertEqual(dogfood_res["halt_reason"], "cost_budget_reached")
            self.assertTrue(dogfood_res["rolled_back"])
            self.assertEqual(target.read_text(encoding="utf-8"), "original\n")
            self.assertIn(
                "Budget guardrails: HALTED (cost_budget_reached)",
                format_dogfood_summary(dogfood_res),
            )


class SharedProviderPoolingTests(unittest.TestCase):
    def test_shared_pool_coordinates_nim_and_gemini_and_header_adaptation(self) -> None:
        clock = _ManualClock(500.0)
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "quota_state.json"
            gov = QuotaGovernor(_policy(), state_path=state_path, clock=clock, sleeper=clock.sleep)

            gem_pool = derive_pool_key(
                provider="google_gemini",
                endpoint_url="https://generativelanguage.googleapis.com/v1beta/openai",
                secret_ref="secret://local_env/workspace/gemini_api_key",
                quota_pool_key="google_gemini:shared_project",
            )
            gem_b1 = derive_bucket_key(
                provider="google_gemini",
                endpoint_url="https://generativelanguage.googleapis.com/v1beta/openai",
                secret_ref="secret://local_env/workspace/gemini_api_key",
                quota_bucket_key="google_gemini:cloud_gemini_free",
            )
            gem_b2 = derive_bucket_key(
                provider="google_gemini",
                endpoint_url="https://generativelanguage.googleapis.com/v1beta/openai",
                secret_ref="secret://local_env/workspace/gemini_api_key",
                quota_bucket_key="google_gemini:cloud_gemini_flash_lite",
            )
            self.assertNotEqual(gem_b1, gem_b2)

            # Concurrency permit on gem_b1 blocks sibling gem_b2 on the same shared project pool.
            gov.acquire(
                gem_b1,
                rpm_limit=5,
                tpm_limit=250000,
                slot_id="cloud_gemini_free",
                pool_key=gem_pool,
            )
            acquired_sibling = threading.Event()

            def _sibling() -> None:
                gov.acquire(
                    gem_b2,
                    rpm_limit=15,
                    tpm_limit=250000,
                    slot_id="cloud_gemini_flash_lite",
                    pool_key=gem_pool,
                )
                acquired_sibling.set()
                gov.release(gem_b2, pool_key=gem_pool)

            worker = threading.Thread(target=_sibling)
            worker.start()
            self.assertFalse(acquired_sibling.wait(0.08))
            gov.release(gem_b1, pool_key=gem_pool)
            self.assertTrue(acquired_sibling.wait(2.0))
            worker.join(timeout=2.0)

            # Live remaining=0 triggers proactive header reset pacing on the shared pool.
            obs = parse_quota_headers(
                {
                    "X-RateLimit-Limit-Requests": "40",
                    "X-RateLimit-Remaining-Requests": "0",
                    "X-RateLimit-Reset-Requests": "7s",
                },
                _PATTERNS,
            )
            self.assertEqual(obs["limit_requests"], 40)
            gov.record_success(
                gem_b1,
                obs,
                rpm_limit=5,
                tpm_limit=250000,
                slot_id="cloud_gemini_free",
                pool_key=gem_pool,
            )
            snap = gov.status()
            pool_row = next(p for p in snap["pools"] if p["pool_key"] == gem_pool)
            self.assertEqual(pool_row["effective_rpm_limit"], 40)
            self.assertGreater(pool_row["cooldown_seconds"], 0.0)
            self.assertEqual(pool_row["concurrency"], 1)
            self.assertIn(
                "pool google_gemini:shared_project:", "\n".join(format_quota_governor_lines(snap))
            )

            # Dynamic routing skips both Gemini siblings while the shared pool is cooling down.
            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            models = [
                {
                    "model_id": "cloud_gemini_free",
                    "provider": "google_gemini",
                    "endpoint_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                    "secret_ref": "secret://local_env/workspace/gemini_api_key",
                    "quota_bucket_key": "google_gemini:cloud_gemini_free",
                    "quota_pool_key": "google_gemini:shared_project",
                },
                {
                    "model_id": "cloud_gemini_flash_lite",
                    "provider": "google_gemini",
                    "endpoint_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                    "secret_ref": "secret://local_env/workspace/gemini_api_key",
                    "quota_bucket_key": "google_gemini:cloud_gemini_flash_lite",
                    "quota_pool_key": "google_gemini:shared_project",
                },
            ]
            cooled = cooled_slot_ids(persisted, models, clock())
            self.assertEqual(cooled, {"cloud_gemini_free", "cloud_gemini_flash_lite"})

            # Reloading restores pool state cleanly.
            reloaded = QuotaGovernor(
                _policy(), state_path=state_path, clock=clock, sleeper=clock.sleep
            )
            restored = next(p for p in reloaded.status()["pools"] if p["pool_key"] == gem_pool)
            self.assertEqual(restored["effective_rpm_limit"], 40)


class QuietChecksAndRoadmapTests(unittest.TestCase):
    def test_quiet_runner_compact_pass_and_full_failure_traceback(self) -> None:
        def ok_runner(
            argv: Sequence[str], _cwd: Path, env: Mapping[str, str]
        ) -> subprocess.CompletedProcess[str]:
            self.assertEqual(env.get("PYTHONUTF8"), "1")
            if any("run_gates" in part for part in argv):
                return subprocess.CompletedProcess(
                    list(argv), 0, "PASS gate_a (1 files)\nPASS gate_b (2 files)\n", ""
                )
            if "coverage" in argv and "run" in argv:
                return subprocess.CompletedProcess(
                    list(argv), 0, "", "Ran 42 tests in 0.12s\n\nOK\n"
                )
            if "coverage" in argv and "report" in argv:
                return subprocess.CompletedProcess(list(argv), 0, "TOTAL 100 10 90%\n", "")
            return subprocess.CompletedProcess(list(argv), 0, "All checks passed!\n", "")

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = quiet_checks.main(["--only", "gates", "--only", "tests"], runner=ok_runner)
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("PASS gates", out)
        self.assertIn("2 gates passed", out)
        self.assertIn("PASS tests", out)
        self.assertIn("Ran 42 tests in 0.12s, coverage 90%", out)
        self.assertIn("SUMMARY: 2/2 checks passed", out)

        def fail_runner(
            argv: Sequence[str], _cwd: Path, _env: Mapping[str, str]
        ) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                list(argv),
                1,
                "",
                "Traceback (most recent call last):\nAssertionError: expected budget halt\n",
            )

        fail_buf = io.StringIO()
        with redirect_stdout(fail_buf):
            rc_fail = quiet_checks.main(
                ["--only", "tests", "--test-target", "tests/sample.py"], runner=fail_runner
            )
        self.assertEqual(rc_fail, 1)
        fail_out = fail_buf.getvalue()
        self.assertIn("FAIL tests (exit 1", fail_out)
        self.assertIn("Traceback (most recent call last):", fail_out)
        self.assertIn("AssertionError: expected budget halt", fail_out)

    def test_roadmap_archived_and_next_slice_ranked(self) -> None:
        completed, completed_err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        self.assertIsNone(completed_err)
        assert completed is not None
        done_ids = {entry["slice_id"] for entry in completed["completed_slices"]}
        self.assertIn("eval-budget-retry-halt-conditions", done_ids)
        roadmap = json.loads(Path("catalogs/roadmap.json").read_text(encoding="utf-8"))
        open_ids = {entry["slice_id"] for entry in roadmap["slices"]}
        self.assertNotIn("eval-budget-retry-halt-conditions", open_ids)
        selection = select_next_roadmap_slice(Path("."))
        self.assertIn(selection["selected_slice"]["slice_id"], open_ids)
        self.assertIn(
            selection["selected_slice"]["priority_tier"], {"immediate", "near_term", "later"}
        )


if __name__ == "__main__":
    unittest.main()
