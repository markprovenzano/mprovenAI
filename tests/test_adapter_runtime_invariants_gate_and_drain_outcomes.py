"""Tests for adapter_runtime_invariants_gate, DrainOutcome StrEnum, and Issue #248 fixes."""

from __future__ import annotations

import contextlib
import io
import json
import re
import subprocess
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters.quota_engine.clock_resets import to_iso_utc
from adapters.quota_engine.drain.budget_ledger import SessionBudgetLedger
from adapters.quota_engine.drain.funnel import DiscoveryFunnelState, DrainWaveState
from adapters.quota_engine.drain.outcomes import DrainOutcome, parse_drain_outcome
from adapters.quota_engine.drain.planner import build_drain_plan
from adapters.quota_engine.drain.preflight import (
    did_drain_result_consume_call,
    summarize_calibrate_runs,
    summarize_funnel_runs,
)
from adapters.quota_engine.drain.runner import run_drain_wave_item
from adapters.runtime_invariants import (
    ALL_INVARIANT_CHECKS,
    run_adapter_runtime_invariants,
)
from adapters.runtime_invariants.fixtures import make_memory_engine, synth_cloud_slot

from mprovenAI.harness.gate_runners.runtime_invariants import (
    _run_adapter_runtime_invariants_gate,
)
from mprovenAI.harness.run_gates import run_gates_from_catalog


class TestAdapterRuntimeInvariantsGate(unittest.TestCase):
    """Verify adapter_runtime_invariants_gate passes fast live and fails closed on regression."""

    def test_gate_passes_live_via_run_gates_under_three_seconds(self) -> None:
        buf = io.StringIO()
        started = time.monotonic()
        with contextlib.redirect_stdout(buf):
            rc = run_gates_from_catalog(only_check_ids=("adapter_runtime_invariants_gate",))
        elapsed = time.monotonic() - started
        out = buf.getvalue()
        self.assertEqual(rc, 0, msg=f"gate failed: {out}")
        match = re.search(r"PASS adapter_runtime_invariants_gate \(\d+ invariants, (\d+)ms\)", out)
        self.assertIsNotNone(match, msg=f"missing PASS timing line: {out}")
        assert match is not None
        internal_ms = int(match.group(1))
        self.assertLess(
            internal_ms, 3000, msg=f"gate internal runtime exceeded 3000ms ({internal_ms}ms): {out}"
        )
        self.assertLess(
            elapsed,
            10.0,
            msg=f"gate subprocess wall-clock exceeded 10s hang guard ({elapsed:.3f}s)",
        )

    def test_gate_fails_closed_when_invariant_contract_breaks(self) -> None:
        self.assertEqual(len(ALL_INVARIANT_CHECKS), 5)

        def broken_check() -> list[str]:
            return ["synthetic invariant regression detected"]

        results = run_adapter_runtime_invariants(checks=[("synth_broken_invariant", broken_check)])
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0].passed)
        self.assertEqual(results[0].name, "synth_broken_invariant")
        self.assertIn("synthetic invariant regression detected", results[0].errors[0])

        fake_payload = json.dumps(
            {
                "passed": False,
                "total_duration_ms": 12,
                "invariants": [
                    {
                        "name": "secret_override_propagation_and_error_taxonomy",
                        "passed": False,
                        "duration_ms": 12,
                        "errors": ["locked Bitwarden was invoked"],
                    }
                ],
            }
        )
        fake_proc = subprocess.CompletedProcess(
            args=["python", "-m", "adapters.runtime_invariants"],
            returncode=1,
            stdout=fake_payload,
            stderr="",
        )
        buf = io.StringIO()
        with (
            patch(
                "mprovenAI.harness.gate_runners.runtime_invariants.subprocess.run",
                return_value=fake_proc,
            ),
            contextlib.redirect_stdout(buf),
        ):
            hit = _run_adapter_runtime_invariants_gate(
                {}, Path("."), Path("catalogs/failures.json")
            )
        self.assertTrue(hit)
        self.assertIn("secret_override_propagation_and_error_taxonomy", buf.getvalue())
        self.assertIn("locked Bitwarden was invoked", buf.getvalue())


class TestDrainOutcomeStrEnumExhaustiveness(unittest.TestCase):
    """Verify DrainOutcome StrEnum compatibility across runner, budget_ledger, funnel, preflight."""

    def test_enum_string_equality_and_invalid_rejection(self) -> None:
        expected = {
            DrainOutcome.DONE: "done",
            DrainOutcome.FAILED: "failed",
            DrainOutcome.HALTED: "halted",
            DrainOutcome.CHECKER_SKIPPED: "checker_skipped",
            DrainOutcome.SKIP: "skip",
            DrainOutcome.POST_RESET_SKIP: "post_reset_skip",
        }
        self.assertEqual(set(DrainOutcome), set(expected))
        for member, raw in expected.items():
            self.assertEqual(member, raw)
            self.assertIs(parse_drain_outcome(member), member)
            self.assertIs(parse_drain_outcome(raw), member)
        with self.assertRaises(ValueError):
            parse_drain_outcome("unknown_outcome")

    def test_run_drain_wave_item_emits_typed_drain_outcomes(self) -> None:
        now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
        engine, store = make_memory_engine(now)
        self.addCleanup(store.close)
        base_item: dict[str, Any] = {
            "provider": "synth_per_model",
            "upstream_model": "synth_typed_model",
            "reset_at_utc": to_iso_utc(now + timedelta(hours=6)),
        }
        session = {"session_id": "drain_synth_outcomes", "status": "running"}

        out_done, _, _ = run_drain_wave_item(
            engine,
            base_item,
            session,
            current=now,
            post_reset=False,
            job_runner=lambda _i: {
                "succeeded": True,
                "trials_recorded": 1,
                "already_recorded": True,
            },
            streaks={},
            max_err=2,
        )
        self.assertIs(out_done, DrainOutcome.DONE)
        self.assertEqual(out_done, "done")

        streaks: dict[str, int] = {}
        out_fail, _, _ = run_drain_wave_item(
            engine,
            base_item,
            session,
            current=now,
            post_reset=False,
            job_runner=lambda _i: {
                "succeeded": False,
                "trials_recorded": 1,
                "already_recorded": True,
            },
            streaks=streaks,
            max_err=2,
        )
        self.assertIs(out_fail, DrainOutcome.FAILED)
        out_halt, _, _ = run_drain_wave_item(
            engine,
            base_item,
            session,
            current=now,
            post_reset=False,
            job_runner=lambda _i: {
                "succeeded": False,
                "trials_recorded": 1,
                "already_recorded": True,
            },
            streaks=streaks,
            max_err=2,
        )
        self.assertIs(out_halt, DrainOutcome.HALTED)

        out_skip, _, _ = run_drain_wave_item(
            engine,
            base_item,
            session,
            current=now,
            post_reset=False,
            job_runner=lambda _i: {"succeeded": True},
            streaks=streaks,
            max_err=2,
        )
        self.assertIs(out_skip, DrainOutcome.SKIP)

        out_chk, _, _ = run_drain_wave_item(
            engine,
            base_item,
            session,
            current=now,
            post_reset=False,
            job_runner=lambda _i: {
                "succeeded": False,
                "checker_only_fault": True,
                "drafter_succeeded": True,
                "trials_recorded": 1,
                "already_recorded": True,
            },
            streaks={},
            max_err=2,
            checker_streaks={},
        )
        self.assertIs(out_chk, DrainOutcome.CHECKER_SKIPPED)

        past_item = {**base_item, "reset_at_utc": to_iso_utc(now - timedelta(minutes=1))}
        out_post, _, _ = run_drain_wave_item(
            engine,
            past_item,
            session,
            current=now,
            post_reset=False,
            job_runner=lambda _i: {"succeeded": True},
            streaks={},
            max_err=2,
        )
        self.assertIs(out_post, DrainOutcome.POST_RESET_SKIP)

    def test_consume_call_budget_ledger_and_wave_state_accept_enum_and_str(self) -> None:
        self.assertTrue(did_drain_result_consume_call(DrainOutcome.DONE, {}))
        self.assertTrue(did_drain_result_consume_call("done", {}))
        self.assertTrue(did_drain_result_consume_call(DrainOutcome.FAILED, {"trials_recorded": 1}))
        self.assertFalse(did_drain_result_consume_call(DrainOutcome.FAILED, {"trials_recorded": 0}))
        self.assertTrue(
            did_drain_result_consume_call(
                DrainOutcome.CHECKER_SKIPPED, {"trials_recorded": 1, "drafter_succeeded": True}
            )
        )
        self.assertFalse(
            did_drain_result_consume_call(
                DrainOutcome.CHECKER_SKIPPED, {"trials_recorded": 1, "drafter_succeeded": False}
            )
        )
        self.assertFalse(did_drain_result_consume_call(DrainOutcome.SKIP, {"trials_recorded": 5}))
        self.assertFalse(
            did_drain_result_consume_call(DrainOutcome.POST_RESET_SKIP, {"trials_recorded": 5})
        )

        item = {
            "provider": "synth_per_model",
            "upstream_model": "synth_m1",
            "session_budget_cap": 3,
            "budget_scope_key": "model:synth_per_model:synth_m1",
            "window_metric": "requests",
            "is_discovered_candidate": True,
            "funnel_stage": "screen",
        }
        ledger = SessionBudgetLedger()
        ledger.reserve(item)
        ledger.settle(item, DrainOutcome.DONE, {"trials_recorded": 1})
        ledger.reserve(item)
        ledger.settle(item, "skip", {"trials_recorded": 0})
        self.assertEqual(ledger.used["model:synth_per_model:synth_m1"], 1)

        state = DrainWaveState()
        state.checker_streaks["synth_per_model:synth_m1"] = 2
        state.note(item, DrainOutcome.DONE, 0.0, {"trials_recorded": 1}, max_err=2)
        state.note(
            item,
            DrainOutcome.CHECKER_SKIPPED,
            0.0,
            {"trials_recorded": 1, "drafter_succeeded": True},
            max_err=2,
        )
        state.note(item, "halted", 0.0, {"trials_recorded": 1}, max_err=2)
        self.assertEqual(state.done, 1)
        self.assertEqual(state.checker_skipped_models, ["synth_per_model:synth_m1"])
        self.assertEqual(state.halted, ["synth_per_model:synth_m1"])

        funnel = DiscoveryFunnelState()
        funnel.note_outcome("synth_per_model:synth_m1", item, DrainOutcome.HALTED, {}, 1)
        self.assertIn("synth_per_model:synth_m1", funnel.infra_halted)


class TestIssue248TacticalDrainFixes(unittest.TestCase):
    """Proofs for Issue #248: blocked_until_utc plan exclusion and total_tokens fallback."""

    def test_blocked_until_utc_excluded_at_plan_time_and_expired_admits(self) -> None:
        now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
        eff_stop = now + timedelta(hours=4)
        reset_after_stop = datetime(2026, 6, 2, 0, 0, 0, tzinfo=UTC)
        engine, store = make_memory_engine(now)
        self.addCleanup(store.close)
        slot = synth_cloud_slot(
            "synth_blocked_slot",
            provider="synth_blocked",
            endpoint_url="https://synth-blocked.invalid/v1",
            upstream_model="synth-blocked-chat",
        )
        models = {"models": [slot]}

        # (a) Remaining > 0 (71/500) AND blocked_until_utc = reset_at_utc > eff_stop -> excluded.
        store.upsert_window(
            {
                "provider": "synth_blocked",
                "scope_type": "model",
                "scope_key": "synth-blocked-chat",
                "window_name": "rpd",
                "metric": "requests",
                "limit_value": 500,
                "used_value": 429,
                "reset_at_utc": to_iso_utc(reset_after_stop),
                "blocked_until_utc": to_iso_utc(reset_after_stop),
                "source": "provider_header",
                "tier_unavailable": False,
                "updated_at_utc": to_iso_utc(now),
            }
        )
        plan_blocked = build_drain_plan(
            engine,
            models,
            mode="calibrate",
            started_at_utc=now,
            ends_at_utc=eff_stop,
            wake_buffer_minutes=0,
            use_post_reset_budget=False,
            include_discovered_candidates=False,
        )
        self.assertEqual(plan_blocked["expiring_first_wave"], [])
        self.assertEqual(plan_blocked["standard_cloud_wave"], [])

        # (b) Blocked until reset_at_utc < eff_stop: excluded if post_reset=False, wakes if True.
        reset_before_stop = now + timedelta(hours=2)
        store.upsert_window(
            {
                "provider": "synth_blocked",
                "scope_type": "model",
                "scope_key": "synth-blocked-chat",
                "window_name": "rpd",
                "metric": "requests",
                "limit_value": 500,
                "used_value": 429,
                "reset_at_utc": to_iso_utc(reset_before_stop),
                "blocked_until_utc": to_iso_utc(reset_before_stop),
                "source": "provider_header",
                "tier_unavailable": False,
                "updated_at_utc": to_iso_utc(now),
            }
        )
        plan_no_post = build_drain_plan(
            engine,
            models,
            mode="calibrate",
            started_at_utc=now,
            ends_at_utc=eff_stop,
            wake_buffer_minutes=0,
            use_post_reset_budget=False,
            include_discovered_candidates=False,
        )
        self.assertEqual(plan_no_post["expiring_first_wave"], [])
        self.assertEqual(plan_no_post["standard_cloud_wave"], [])

        plan_post = build_drain_plan(
            engine,
            models,
            mode="calibrate",
            started_at_utc=now,
            ends_at_utc=eff_stop,
            wake_buffer_minutes=0,
            use_post_reset_budget=True,
            include_discovered_candidates=False,
        )
        self.assertEqual(
            [r["slot_id"] for r in plan_post["expiring_first_wave"]], ["synth_blocked_slot"]
        )

        # (c) Expired blocked_until_utc <= current clears on refresh and admits normally.
        store.upsert_window(
            {
                "provider": "synth_blocked",
                "scope_type": "model",
                "scope_key": "synth-blocked-chat",
                "window_name": "rpd",
                "metric": "requests",
                "limit_value": 500,
                "used_value": 100,
                "reset_at_utc": to_iso_utc(reset_after_stop),
                "blocked_until_utc": to_iso_utc(now - timedelta(minutes=5)),
                "source": "provider_header",
                "tier_unavailable": False,
                "updated_at_utc": to_iso_utc(now - timedelta(minutes=10)),
            }
        )
        plan_expired = build_drain_plan(
            engine,
            models,
            mode="calibrate",
            started_at_utc=now,
            ends_at_utc=eff_stop,
            wake_buffer_minutes=0,
            use_post_reset_budget=False,
            include_discovered_candidates=False,
        )
        self.assertEqual(
            [r["slot_id"] for r in plan_expired["standard_cloud_wave"]], ["synth_blocked_slot"]
        )

    def test_summarize_runs_fallback_sums_input_and_output_tokens(self) -> None:
        runs = [
            {"status": "ok", "input_tokens": 120, "output_tokens": 45, "estimated_cost_usd": 0.0},
            {"status": "ok", "input_tokens": 80, "output_tokens": 55, "estimated_cost_usd": 0.0},
            {
                "status": "ok",
                "total_tokens": 250,
                "input_tokens": 100,
                "output_tokens": 50,
                "estimated_cost_usd": 0.0,
            },
        ]
        cal = summarize_calibrate_runs(runs)
        fun = summarize_funnel_runs(runs, "screen")
        self.assertEqual(cal["total_tokens"], 550)
        self.assertEqual(fun["total_tokens"], 550)


if __name__ == "__main__":
    unittest.main()
