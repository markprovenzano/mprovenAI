"""Synthetic regressions for Offline / Sleep Window Drain planner and CLI."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from collections.abc import Mapping
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from adapters.cli import _LIVE_UNLOCK_VERBS, build_unified_cli_parser, run_unified_cli
from adapters.quota_engine.catalog import load_provider_quotas_catalog
from adapters.quota_engine.drain.planner import (
    build_drain_plan,
    parse_drain_window,
    run_drain_session,
)
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_engine.report import format_drain_plan
from adapters.quota_engine.sqlite_store import RuntimeStateStore


def _synth_drain_catalog() -> dict[str, Any]:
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
                "provider_id": "google_gemini",
                "tier": "free",
                "limit_scope": "per_model",
                "count_failed_requests_against_quota": True,
                "reset_timezone": "America/Los_Angeles",
                "account_windows": [],
                "model_default_windows": [
                    {
                        "window_name": "rpm",
                        "metric": "requests",
                        "limit": 50,
                        "reset_policy": "rolling_seconds",
                        "window_seconds": 60,
                    },
                    {
                        "window_name": "rpd",
                        "metric": "requests",
                        "limit": 20,
                        "reset_policy": "calendar_midnight_tz",
                        "timezone": "America/Los_Angeles",
                    },
                ],
                "status": "active",
            },
            {
                "provider_id": "openrouter",
                "tier": "free",
                "limit_scope": "hybrid",
                "count_failed_requests_against_quota": False,
                "reset_timezone": "UTC",
                "account_windows": [
                    {
                        "window_name": "free_rpd",
                        "metric": "requests",
                        "limit": 50,
                        "reset_policy": "calendar_midnight_tz",
                        "timezone": "UTC",
                    }
                ],
                "model_default_windows": [],
                "status": "active",
            },
            {
                "provider_id": "groq",
                "tier": "free",
                "limit_scope": "per_model",
                "count_failed_requests_against_quota": False,
                "reset_timezone": "UTC",
                "account_windows": [],
                "model_default_windows": [
                    {
                        "window_name": "rpd",
                        "metric": "requests",
                        "limit": 1000,
                        "reset_policy": "calendar_midnight_tz",
                        "timezone": "UTC",
                    }
                ],
                "status": "active",
            },
            {
                "provider_id": "local_gpu",
                "tier": "local_unlimited",
                "limit_scope": "unlimited",
                "count_failed_requests_against_quota": False,
                "reset_timezone": "UTC",
                "account_windows": [],
                "model_default_windows": [],
                "status": "active",
            },
        ],
    }


def _synth_models() -> dict[str, Any]:
    return {
        "models": [
            {
                "model_id": "synth_local_rtx",
                "provider": "local_gpu",
                "endpoint_url": "http://localhost:11434/v1",
                "upstream_model": "synth_local_llama",
                "cost_per_1m_input": 0.0,
                "cost_per_1m_output": 0.0,
                "status": "active",
            },
            {
                "model_id": "synth_gem_a",
                "provider": "google_gemini",
                "endpoint_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                "upstream_model": "synth_gem_alpha",
                "cost_per_1m_input": 0.0,
                "cost_per_1m_output": 0.0,
                "status": "active",
            },
            {
                "model_id": "synth_gem_b",
                "provider": "google_gemini",
                "endpoint_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                "upstream_model": "synth_gem_beta",
                "cost_per_1m_input": 0.0,
                "cost_per_1m_output": 0.0,
                "status": "active",
            },
            {
                "model_id": "synth_or_free",
                "provider": "openrouter",
                "endpoint_url": "https://openrouter.ai/api/v1",
                "upstream_model": "synth_or_mistral",
                "cost_per_1m_input": 0.0,
                "cost_per_1m_output": 0.0,
                "status": "active",
            },
            {
                "model_id": "synth_groq_high",
                "provider": "groq",
                "endpoint_url": "https://api.groq.com/openai/v1",
                "upstream_model": "synth_groq_model",
                "cost_per_1m_input": 0.0,
                "cost_per_1m_output": 0.0,
                "status": "active",
            },
        ]
    }


class OfflineWindowDrainPlannerTests(unittest.TestCase):
    def _make_engine(self, clock_box: list[datetime]) -> UnifiedQuotaEngine:
        cat = load_provider_quotas_catalog(payload=_synth_drain_catalog())
        store = RuntimeStateStore(db_path=":memory:")
        self.addCleanup(store.close)
        return UnifiedQuotaEngine(catalog=cat, store=store, clock=lambda: clock_box[0])

    def test_parse_drain_window_for_until_midnight_roll_and_until_reset(self) -> None:
        # 23:00 EST == 04:00 UTC next day
        est = timezone(timedelta(hours=-5), name="EST")
        now_utc = datetime(2026, 1, 16, 4, 0, 0, tzinfo=UTC)
        engine = self._make_engine([now_utc])

        start_8h, end_8h, label_8h = parse_drain_window(
            for_duration="8h", engine=engine, now=now_utc, local_tz=est
        )
        self.assertEqual(end_8h - start_8h, timedelta(hours=8))
        self.assertEqual(label_8h, "for:8h")

        # --until 07:00 from 23:00 EST rolls across midnight to 07:00 EST (+8h).
        start_u, end_u, _ = parse_drain_window(
            until_clock="07:00", engine=engine, now=now_utc, local_tz=est
        )
        self.assertEqual(end_u - start_u, timedelta(hours=8))
        self.assertEqual(start_u, now_utc)

        # --until-reset picks Pacific midnight (08:00 UTC) ahead of UTC midnight.
        _, end_r, label_r = parse_drain_window(
            until_reset=True, engine=engine, now=now_utc, local_tz=est
        )
        self.assertEqual(label_r, "until_reset")
        self.assertEqual(end_r, datetime(2026, 1, 16, 8, 0, 0, tzinfo=UTC))

    def test_expiring_first_ordering_concurrent_lanes_and_diversity(self) -> None:
        # At 04:00 UTC (23:00 EST), Pacific midnight is in 4h (08:00 UTC), UTC midnight is in 20h.
        now = datetime(2026, 1, 16, 4, 0, 0, tzinfo=UTC)
        engine = self._make_engine([now])
        plan = build_drain_plan(
            engine,
            _synth_models(),
            mode="calibrate",
            started_at_utc=now,
            ends_at_utc=now + timedelta(hours=8),
            wake_buffer_minutes=15,
            use_post_reset_budget=False,
        )
        expiring_ids = [row["slot_id"] for row in plan["expiring_first_wave"]]
        local_ids = [row["slot_id"] for row in plan["local_lanes"]]
        self.assertEqual(set(expiring_ids), {"synth_gem_a", "synth_gem_b"})
        # Untested scarce-RPD OpenRouter enters Wave 2 strictly under Layer 1 activation_bootstrap
        # (capped at min_samples_for_advisory=3), while work mode keeps scarce-RPD out of Wave 2.
        std_by_id = {row["slot_id"]: row for row in plan["standard_cloud_wave"]}
        self.assertIn("synth_groq_high", std_by_id)
        self.assertEqual(std_by_id["synth_groq_high"]["pacing_layer"], "reset_proportional")
        self.assertEqual(std_by_id["synth_or_free"]["pacing_layer"], "activation_bootstrap")
        self.assertEqual(std_by_id["synth_or_free"]["session_budget_cap"], 3)
        work_plan = build_drain_plan(
            engine,
            _synth_models(),
            mode="work",
            started_at_utc=now,
            ends_at_utc=now + timedelta(hours=8),
            wake_buffer_minutes=15,
            use_post_reset_budget=False,
        )
        self.assertEqual(
            [row["slot_id"] for row in work_plan["standard_cloud_wave"]], ["synth_groq_high"]
        )
        self.assertEqual(local_ids, ["synth_local_rtx"])
        # Per-model siblings get distinct concurrent lane keys.
        self.assertIn("google_gemini:synth_gem_alpha", plan["concurrent_lane_keys"])
        self.assertIn("google_gemini:synth_gem_beta", plan["concurrent_lane_keys"])
        # Every planned cloud lane pairs with a distinct-provider diverse checker.
        for item in plan["expiring_first_wave"]:
            self.assertNotIn(item["checker_slot_id"], {"synth_gem_a", "synth_gem_b"})

    def test_zero_reserve_drop_restoration_post_reset_protection_and_brief(self) -> None:
        clock = [datetime(2026, 1, 16, 4, 0, 0, tzinfo=UTC)]
        engine = self._make_engine(clock)
        slot_a = _synth_models()["models"][1]
        slot_b = _synth_models()["models"][2]
        # Consume 16/20 on slot_a (4 left -> blocked by daytime 20% reserve, admitted in drain)
        # and 20/20 on slot_b (exhausted before midnight, would refresh at 08:00 UTC).
        for _ in range(16):
            engine.record_call_result(slot_a, status_code=200, succeeded=True, now=clock[0])
        for _ in range(20):
            engine.record_call_result(slot_b, status_code=200, succeeded=True, now=clock[0])
        self.assertFalse(engine.check_admission(slot_a, stakes="standard", now=clock[0]).admitted)
        self.assertEqual(
            engine.check_admission(slot_a, stakes="standard", now=clock[0]).reason,
            "interactive_reserve_protected",
        )

        executed: list[str] = []
        lock = threading.Lock()

        def fake_runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
            sid = str(item["slot_id"])
            with lock:
                executed.append(sid)
                # After wave 1 runs synth_gem_a, advance clock past Pacific midnight (08:00 UTC)
                # so exhausted synth_gem_b's fresh post-reset allowance stays untouched.
                if sid == "synth_gem_a":
                    clock[0] = datetime(2026, 1, 16, 8, 5, 0, tzinfo=UTC)
                elif (
                    sid == "synth_groq_high"
                    and executed.count("synth_groq_high") > 1
                    and clock[0] >= datetime(2026, 1, 16, 8, 5, 0, tzinfo=UTC)
                ):
                    clock[0] = datetime(2026, 1, 16, 12, 0, 0, tzinfo=UTC)
            return {"succeeded": True, "status_code": 200, "total_tokens": 100}

        with tempfile.TemporaryDirectory() as tmp:
            summary = run_drain_session(
                engine,
                _synth_models(),
                mode="calibrate",
                for_duration="8h",
                wake_buffer_minutes=15,
                use_post_reset_budget=False,
                reports_dir=Path(tmp),
                job_runner=fake_runner,
                now=clock[0],
            )
            self.assertFalse(summary["catalogs_mutated"])
            self.assertEqual(summary["status"], "completed")
            # synth_gem_a ran at 17/20 because reserve dropped to 0% during drain.
            self.assertIn("synth_gem_a", executed)
            # synth_gem_b was skipped after Pacific midnight because use_post_reset_budget=False.
            self.assertNotIn("synth_gem_b", executed)
            self.assertGreaterEqual(summary["metrics"]["post_reset_skipped"], 1)
            brief_file = Path(summary["morning_brief_path"])
            self.assertTrue(brief_file.is_file())
            brief_text = brief_file.read_text(encoding="utf-8")
            self.assertIn("Morning Brief", brief_text)
            self.assertIn("Catalogs Mutated**: `False`", brief_text)
            # After drain completes, interactive reserve is automatically restored.
            post_drain_time = datetime(2026, 1, 16, 4, 30, 0, tzinfo=UTC)
            self.assertFalse(
                engine.check_admission(slot_a, stakes="standard", now=post_drain_time).admitted
            )

        with self.assertRaises(ValueError):
            run_drain_session(
                engine,
                _synth_models(),
                for_duration="1h",
                reports_dir=Path("catalogs/drain_reports"),
            )

    def test_wake_buffer_stop_and_drain_cli_flags(self) -> None:
        # Start at 07:50 UTC with 20m duration and 15m wake buffer -> effective stop 07:55 UTC.
        now = datetime(2026, 1, 16, 7, 50, 0, tzinfo=UTC)
        clock = [now]
        engine = self._make_engine(clock)
        called: list[str] = []
        lock = threading.Lock()

        def advancing_runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
            with lock:
                called.append(str(item["slot_id"]))
                clock[0] = datetime(2026, 1, 16, 7, 56, 0, tzinfo=UTC)  # past wake buffer
            return {"succeeded": True, "status_code": 200}

        with tempfile.TemporaryDirectory() as tmp:
            summary = run_drain_session(
                engine,
                _synth_models(),
                mode="work",
                for_duration="20m",
                wake_buffer_minutes=15,
                reports_dir=Path(tmp),
                job_runner=advancing_runner,
                now=now,
            )
            self.assertEqual(summary["metrics"]["waves_executed"], 1)
            # Only non-scarce Wave 2 (synth_groq_high) + local lane execute before 07:55 UTC cutoff.
            self.assertEqual(set(called), {"synth_groq_high", "synth_local_rtx"})
            self.assertIn("Offline / Sleep Window Drain Plan", format_drain_plan(summary))

        self.assertIn("drain", _LIVE_UNLOCK_VERBS)
        parser = build_unified_cli_parser()
        args = parser.parse_args(
            [
                "drain",
                "--for",
                "8h",
                "--mode",
                "calibrate",
                "--wake-buffer-minutes",
                "15",
                "--max-cost-usd",
                "0.0",
                "--secret-backend",
                "local_env",
                "--no-prompt",
                "--dry-run",
                "--json",
            ]
        )
        self.assertEqual(args.verb, "drain")
        self.assertTrue(args.dry_run)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = run_unified_cli(
                [
                    "drain",
                    "--for",
                    "2h",
                    "--mode",
                    "calibrate",
                    "--dry-run",
                    "--no-prompt",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["status"], "dry_run")
        self.assertFalse(parsed["catalogs_mutated"])


if __name__ == "__main__":
    unittest.main()
