"""Anti-mock regression proofs 1 & 2: checker-fault isolation and lineage-aware selection."""

from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.eval_parts.digest import (
    build_routing_feedback_snapshot,
    digest_trajectory_jsonl,
    summarize_sweep_results,
)
from adapters.eval_parts.metrics import extract_run_metric, trajectory_to_run_record
from adapters.eval_parts.quarantine import slot_quarantine_state
from adapters.eval_parts.scoreboard import (
    derive_actionable_recommendations,
    format_actionable_scoreboard,
)
from adapters.model_check_parts.gate_loop import run_drafter_checker_gate_loop
from adapters.quota_engine.catalog import load_provider_quotas_catalog
from adapters.quota_engine.drain.runner import execute_drain_waves
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_engine.sqlite_store import RuntimeStateStore
from adapters.secret_parts.bitwarden import BitwardenCommandResult, BitwardenSecretResolver
from adapters.transport import HttpTransportResponse


def _slot(slot_id: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "model_id": slot_id,
        "provider": "synth_cloud_a",
        "adapter_type": "openai_compatible",
        "endpoint_url": "https://synth-a.invalid/v1",
        "upstream_model": "synth-org/synth-beta-70b",
        "api_path": "/chat/completions",
        "health_paths": ["/models"],
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "secret_ref": "secret://bitwarden/workspace/synth_a_key",
        "fallback_chain": [],
        "context_window": 32768,
        "max_output_tokens": 512,
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "latency_p95_ms": 800,
        "tier": "balanced",
        "privacy_tier": "cloud_zero_retention",
        "rpm_limit": 30,
        "tpm_limit": 100000,
        "timeout_seconds": 30,
        "status": "active",
    }
    base.update(overrides)
    return base


def _local_slot(slot_id: str, upstream: str) -> dict[str, Any]:
    return _slot(
        slot_id,
        provider="local_gpu",
        adapter_type="ollama",
        endpoint_url="http://localhost:11434/v1",
        upstream_model=upstream,
        secret_ref=None,
        privacy_tier="local_only",
    )


def _ok_chat(text: str = '{"summary":"ok","status":"ready","next_action":"proceed"}') -> Any:
    return HttpTransportResponse(
        status_code=200,
        body=json.dumps(
            {
                "choices": [{"message": {"content": text}}],
                "usage": {"prompt_tokens": 24, "completion_tokens": 18},
            }
        ),
        headers={"Content-Type": "application/json"},
        latency_ms=42,
    )


def _synth_quota_catalog() -> dict[str, Any]:
    return {
        "schema_maturity": "provisional",
        "scarcity_policy": {
            "scarce_rpd_ceiling": 100,
            "utilization_ramp_hours_before_reset": 4.0,
            "interactive_reserve_ratio": 0.2,
            "default_upstream_burst_cooldown_seconds": 120,
        },
        "offline_drain_policy": {
            "default_wake_buffer_minutes": 15,
            "default_max_cost_usd": 0.0,
            "allow_post_reset_budget_by_default": False,
            "default_modes": ["calibrate", "work", "mixed"],
            "max_consecutive_infra_errors_per_model": 3,
        },
        "providers": [
            {
                "provider_id": "local_gpu",
                "tier": "local_unlimited",
                "limit_scope": "unlimited",
                "count_failed_requests_against_quota": False,
                "reset_timezone": "UTC",
                "account_windows": [],
                "model_default_windows": [],
                "status": "active",
            }
        ],
    }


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
        self.assertEqual(metric["fault_owner"], "checker")
        self.assertEqual(metric["fault_role"], "checker")
        self.assertTrue(metric["checker_infra"])
        self.assertIsNone(metric["reward_signal"])
        self.assertFalse(metric["dead_model"])
        self.assertTrue(metric["checker_failure_ids"])

        summary = summarize_sweep_results([metric])
        stats = summary["by_slot"]["synth_local_drafter"]
        quarantined, q_reason = slot_quarantine_state(stats, slot_id="synth_local_drafter")
        self.assertFalse(quarantined, msg=f"unexpected quarantine: {q_reason}")
        self.assertEqual(stats["dead_model_hits"], 0)
        self.assertGreaterEqual(stats["avg_reward"], 0.0)
        fb = build_routing_feedback_snapshot(summary)
        self.assertNotIn("synth_local_drafter", fb["quarantined_slots"])
        board = format_actionable_scoreboard({"summary": summary, "runs": [metric]})
        self.assertNotIn("[QUARANTINED]", board)
        self.assertNotIn("-1.00", board)
        recs = derive_actionable_recommendations(summary)
        self.assertFalse(any("[QUARANTINED]" in line for line in recs))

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
        self.assertEqual(legacy_row["fault_owner"], "checker")
        self.assertEqual(legacy_row["fault_role"], "checker")
        self.assertTrue(legacy_row["checker_infra"])
        self.assertFalse(legacy_row["dead_model"])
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
        now = datetime(2026, 12, 31, 1, 0, 0, tzinfo=UTC)
        cat = load_provider_quotas_catalog(payload=_synth_quota_catalog())
        store = RuntimeStateStore(db_path=":memory:")
        self.addCleanup(store.close)
        engine = UnifiedQuotaEngine(catalog=cat, store=store, clock=lambda: now)
        plan: dict[str, Any] = {
            "mode": "calibrate",
            "started_at_utc": now.isoformat().replace("+00:00", "Z"),
            "ends_at_utc": (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
            "effective_stop_utc": (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
            "wake_buffer_minutes": 0,
            "use_post_reset_budget": False,
            "max_cost_usd": 0.0,
            "max_consecutive_infra_errors_per_model": 2,
            "expiring_first_wave": [],
            "standard_cloud_wave": [],
            "local_lanes": [
                {
                    "slot_id": "synth_local_drafter",
                    "provider": "local_gpu",
                    "upstream_model": "synth-alpha:8b",
                    "endpoint_url": "http://localhost:11434/v1",
                    "lane_key": "local_gpu",
                    "checker_slot_id": "synth_cloud_checker",
                }
            ],
        }
        session = {"session_id": "drain_iso", "status": "running", "budget_plan": plan}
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
        self.assertEqual(calls, 4)
        self.assertEqual(metrics["infra_halted_models"], [])


if __name__ == "__main__":
    unittest.main()
