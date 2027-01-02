"""Anti-mock regression proofs 1 & 2: checker-fault isolation and lineage-aware selection."""

from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.drain.execution.runner import execute_drain_waves
from adapters.drain.reporting.brief import format_morning_brief_markdown
from adapters.eval_parts.faults.quarantine import slot_quarantine_state
from adapters.eval_parts.scoring.digest import (
    build_routing_feedback_snapshot,
    digest_trajectory_jsonl,
    summarize_sweep_results,
)
from adapters.eval_parts.scoring.metrics import extract_run_metric, trajectory_to_run_record
from adapters.eval_parts.scoring.scoreboard import (
    derive_actionable_recommendations,
    format_actionable_scoreboard,
)
from adapters.model_check_parts.gate_loop import run_drafter_checker_gate_loop
from adapters.quota_engine.catalog import load_provider_quotas_catalog
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_engine.sqlite_store import RuntimeStateStore
from adapters.secret_parts.bitwarden import BitwardenCommandResult, BitwardenSecretResolver
from adapters.transport import HttpTransportResponse
from tests.test_lineage_aware_checker_selection import (
    _local_slot,
    _slot,
    _synth_quota_catalog,
)


def _ok_chat(text: str = '{"summary":"ok","status":"ready","next_action":"proceed"}') -> Any:
    body = {
        "choices": [{"message": {"content": text}}],
        "usage": {"prompt_tokens": 24, "completion_tokens": 18},
    }
    return HttpTransportResponse(200, json.dumps(body), {"Content-Type": "application/json"}, 42)


def _drain_fixture(  # noqa: PLR0913
    case: unittest.TestCase,
    *,
    session_id: str,
    max_err: int,
    max_cost: float = 0.0,
    cloud_wave: list[dict[str, Any]] | None = None,
    local_lanes: list[dict[str, Any]] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> tuple[datetime, UnifiedQuotaEngine, dict[str, Any], dict[str, Any]]:
    now = datetime(2026, 12, 31, 1, 0, 0, tzinfo=UTC)
    store = RuntimeStateStore(db_path=":memory:")
    case.addCleanup(store.close)
    engine = UnifiedQuotaEngine(
        catalog=load_provider_quotas_catalog(payload=_synth_quota_catalog()),
        store=store,
        clock=clock or (lambda: now),
    )
    end_iso = (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    plan: dict[str, Any] = {
        "mode": "calibrate",
        "started_at_utc": now.isoformat().replace("+00:00", "Z"),
        "ends_at_utc": end_iso,
        "effective_stop_utc": end_iso,
        "wake_buffer_minutes": 0,
        "use_post_reset_budget": False,
        "max_cost_usd": max_cost,
        "max_consecutive_infra_errors_per_model": max_err,
        "expiring_first_wave": [],
        "standard_cloud_wave": cloud_wave or [],
        "local_lanes": local_lanes or [],
    }
    return now, engine, plan, {"session_id": session_id, "status": "running", "budget_plan": plan}


class TestProof1CheckerFaultIsolation(unittest.TestCase):
    """Healthy drafter + failed checker never quarantines, penalizes, or infra-halts drafter."""

    def test_gate_loop_quarantine_scoreboard_and_historical_trace_isolate_checker_fault(
        self,
    ) -> None:
        drafter = _local_slot("synth_local_drafter", "synth-alpha:8b")
        checker = _slot(
            "synth_cloud_checker",
            provider="synth_cloud_a",
            upstream_model="synth-org/synth-beta-70b",
            secret_ref="secret://bitwarden/workspace/synth_locked_key",
        )
        locked_bw = BitwardenSecretResolver(
            command_runner=lambda _a: BitwardenCommandResult(1, "", "vault is locked"),
            session_getter=lambda _k: "dummy-nonempty-bw-session",
        )
        report = run_drafter_checker_gate_loop(
            "Emit compact affirmative JSON.",
            drafter_slot_id="synth_local_drafter",
            checker_slot_id="synth_cloud_checker",
            models_catalog={"models": [drafter, checker]},
            secrets_catalog={"adapters": [{"id": "bitwarden", "status": "active"}]},
            secret_resolver=locked_bw,
            http_transport=lambda _u, _h, _b, _t: _ok_chat(),
            expect_audit_verdict=True,
        )
        self.assertEqual(report["drafter"]["status"], "ok")
        self.assertGreater(report["drafter"]["output_tokens"], 0)
        self.assertEqual(report["mismatch_checker"]["status"], "error")
        self.assertEqual(report["mismatch_checker"]["latency_ms"], 0)
        job = {
            "pass_index": 1,
            "tested_role": "drafter",
            "slot_id": "synth_local_drafter",
            "display_slot_id": "synth_local_drafter",
            "checker_slot_id": "synth_cloud_checker",
            "case": {"case_id": "synth_case_1", "step_name": "eval_synth_case_1"},
        }
        metric = extract_run_metric(job, report, local_slots={"synth_local_drafter"})
        self.assertEqual((metric["fault_owner"], metric["fault_role"]), ("checker", "checker"))
        self.assertTrue(metric["checker_infra"] and metric["checker_failure_ids"])
        self.assertIsNone(metric["reward_signal"])
        self.assertFalse(metric["dead_model"])
        summary = summarize_sweep_results([metric])
        stats = summary["by_slot"]["synth_local_drafter"]
        quarantined, q_reason = slot_quarantine_state(stats, slot_id="synth_local_drafter")
        self.assertFalse(quarantined, msg=f"unexpected quarantine: {q_reason}")
        self.assertEqual(stats["dead_model_hits"], 0)
        self.assertGreaterEqual(stats["avg_reward"], 0.0)
        self.assertNotIn(
            "synth_local_drafter", build_routing_feedback_snapshot(summary)["quarantined_slots"]
        )
        board = format_actionable_scoreboard({"summary": summary, "runs": [metric]})
        self.assertNotIn("[QUARANTINED]", board)
        self.assertNotIn("-1.00", board)
        self.assertFalse(
            any("[QUARANTINED]" in line for line in derive_actionable_recommendations(summary))
        )
        legacy_trace = {
            "harness_id": "dev",
            "step_name": "eval_baseline_structured_handoff",
            "phase_before": "DRAFT_AND_CHECK",
            "phase_after": None,
            "status": "blocked",
            "reward_signal": -1.0,
            "goal_complexity": "standard",
            "selected_model_id": "synth_local_drafter",
            "input_tokens": 24,
            "output_tokens": 18,
            "latency_ms": 42,
            "failure_ids": ["model_unavailable"],
            "checker_evaluation": {
                "drafter_model_id": "synth_local_drafter",
                "checker_model_id": "synth_cloud_checker",
                "agreement_status": "blocked",
                "gate_passed": True,
                "gate_hit_count": 0,
                "drafter_latency_ms": 42,
                "checker_latency_ms": 0,
                "total_latency_ms": 42,
            },
        }
        legacy_row = trajectory_to_run_record(legacy_trace)
        self.assertEqual(
            (legacy_row["fault_owner"], legacy_row["fault_role"]), ("checker", "checker")
        )
        self.assertTrue(legacy_row["checker_infra"] and not legacy_row["dead_model"])
        self.assertIsNone(legacy_row["reward_signal"])
        with tempfile.TemporaryDirectory() as tmp:
            trace_file = Path(tmp) / "legacy.jsonl"
            trace_file.write_text(json.dumps(legacy_trace) + "\n", encoding="utf-8")
            digested = digest_trajectory_jsonl(trace_file)
            self.assertNotIn(
                "synth_local_drafter", digested["routing_feedback"]["quarantined_slots"]
            )
            self.assertEqual(
                digested["summary"]["by_slot"]["synth_local_drafter"]["dead_model_hits"], 0
            )
            self.assertGreaterEqual(
                digested["summary"]["by_slot"]["synth_local_drafter"]["avg_reward"], 0.0
            )

    def test_drain_lane_does_not_infra_halt_drafter_on_repeated_checker_faults(self) -> None:
        lane = {
            "slot_id": "synth_local_drafter",
            "provider": "local_gpu",
            "upstream_model": "synth-alpha:8b",
            "endpoint_url": "http://localhost:11434/v1",
            "lane_key": "local_gpu",
            "checker_slot_id": "synth_cloud_checker",
        }
        _now, engine, plan, session = _drain_fixture(
            self, session_id="drain_iso", max_err=2, local_lanes=[lane]
        )
        calls = 0

        def checker_failing_runner(_item: Mapping[str, Any]) -> Mapping[str, Any]:
            nonlocal calls
            calls += 1
            return {
                "succeeded": False,
                "drafter_succeeded": True,
                "fault_role": "checker",
                "checker_only_fault": True,
                "checker_failure_ids": ["secret_unavailable"],
                "status_code": 200,
                "trials_recorded": 1,
                "already_recorded": True,
            }

        metrics = execute_drain_waves(
            engine,
            plan,
            session,
            job_runner=checker_failing_runner,
            max_iterations=4,
            warehouse_projector=lambda: {"rows_ingested": 0},
        )
        self.assertEqual(calls, 2)
        self.assertEqual(metrics["infra_halted_models"], [])
        self.assertEqual(metrics["checker_skipped_models"], ["local_gpu:synth-alpha:8b"])

    def test_time_bounded_drain_stops_spinning_on_persistent_checker_unavailable(self) -> None:
        base = datetime(2026, 12, 31, 1, 0, 0, tzinfo=UTC)
        tick = 0

        def _clock() -> datetime:
            nonlocal tick
            tick += 1
            return base + timedelta(seconds=tick)

        lane = {
            "slot_id": "synth_local_drafter",
            "provider": "local_gpu",
            "upstream_model": "synth-alpha:8b",
            "endpoint_url": "http://localhost:11434/v1",
            "lane_key": "local_gpu",
            "checker_slot_id": None,
        }
        _now, engine, plan, session = _drain_fixture(
            self, session_id="drain_spin", max_err=3, local_lanes=[lane], clock=_clock
        )
        calls, spin_guard_limit = 0, 10

        def _unavail_runner(_item: Mapping[str, Any]) -> Mapping[str, Any]:
            nonlocal calls
            calls += 1
            if calls > spin_guard_limit:
                raise AssertionError("spin loop on persistent checker_unavailable")
            return {
                "succeeded": False,
                "drafter_succeeded": False,
                "fault_role": "checker",
                "checker_only_fault": True,
                "checker_failure_ids": ["checker_unavailable"],
                "status_code": 200,
                "trials_recorded": 1,
                "already_recorded": True,
            }

        metrics = execute_drain_waves(
            engine, plan, session, job_runner=_unavail_runner, clock=_clock, max_iterations=None
        )
        self.assertEqual(calls, 3)
        self.assertEqual(metrics["infra_halted_models"], [])
        self.assertEqual(metrics["calls_by_model"], {})
        self.assertEqual(metrics["checker_skipped_models"], ["local_gpu:synth-alpha:8b"])
        brief = format_morning_brief_markdown({**session, "metrics": metrics})
        self.assertIn("Checker-Skipped Models", brief)
        self.assertIn("local_gpu:synth-alpha:8b", brief)

    def test_paced_budget_and_cost_settle_on_checker_skipped_when_drafter_succeeded(self) -> None:
        now = datetime(2026, 12, 31, 1, 0, 0, tzinfo=UTC)
        cloud_lane = {
            "slot_id": "synth_cloud_paced",
            "provider": "synth_cloud_a",
            "upstream_model": "synth-beta-70b",
            "lane_key": "synth_cloud_a:synth-beta-70b",
            "checker_slot_id": "synth_cloud_checker",
            "pacing_layer": "activation_bootstrap",
            "session_budget_cap": 2,
            "budget_scope_key": "synth_cloud_a:synth-beta-70b:activation_bootstrap",
            "remaining_requests": 50,
            "limit_requests": 50,
            "reset_at_utc": (now + timedelta(hours=12)).isoformat().replace("+00:00", "Z"),
        }
        _now, engine, plan, session = _drain_fixture(
            self, session_id="drain_cap", max_err=5, max_cost=1.0, cloud_wave=[cloud_lane]
        )
        calls, proj_runs = 0, 0

        def _checker_fault_runner(_item: Mapping[str, Any]) -> Mapping[str, Any]:
            nonlocal calls
            calls += 1
            return {
                "succeeded": False,
                "drafter_succeeded": True,
                "fault_role": "checker",
                "checker_only_fault": True,
                "checker_failure_ids": ["provider_timeout"],
                "status_code": 200,
                "trials_recorded": 1,
                "cost_usd": 0.005,
                "already_recorded": True,
            }

        def _projector() -> Mapping[str, Any]:
            nonlocal proj_runs
            proj_runs += 1
            return {"rows_ingested": 2}

        metrics = execute_drain_waves(
            engine,
            plan,
            session,
            job_runner=_checker_fault_runner,
            max_iterations=10,
            warehouse_projector=_projector,
        )
        self.assertEqual(calls, 2)
        self.assertEqual(metrics["calls_by_model"], {"synth_cloud_a:synth-beta-70b": 2})
        self.assertAlmostEqual(metrics["estimated_cost_usd"], 0.01, places=6)
        self.assertEqual((proj_runs, metrics["warehouse_trials_projected"]), (1, 2))
        self.assertEqual((metrics["jobs_completed"], metrics["infra_halted_models"]), (0, []))


if __name__ == "__main__":
    unittest.main()
