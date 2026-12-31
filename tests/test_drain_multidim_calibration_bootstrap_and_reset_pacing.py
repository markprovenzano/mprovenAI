"""Anti-mock behavioral proofs for multi-dim drain calibration, bootstrap, and reset pacing."""

from __future__ import annotations

import inspect
import json
import sqlite3
import tempfile
import unittest
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters.cli import build_unified_cli_parser
from adapters.eval_sweep import run_eval_sweep
from adapters.quota_engine.catalog import load_provider_quotas_catalog
from adapters.quota_engine.clock_resets import to_iso_utc
from adapters.quota_engine.drain.budget_ledger import transition_item_after_reset
from adapters.quota_engine.drain.helpers import _probe_warm_local_models
from adapters.quota_engine.drain.modes import (
    build_default_drain_job_runner,
    format_drain_plan,
    format_morning_brief_markdown,
)
from adapters.quota_engine.drain.pacing import (
    compute_proportional_budget,
    window_duration_seconds_for_reset,
)
from adapters.quota_engine.drain.planner import build_drain_plan, run_drain_session
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_engine.sqlite_store import RuntimeStateStore, blank_window_row
from adapters.transport import HttpTransportResponse

_GEM_EP = "https://generativelanguage.googleapis.com/v1beta/openai"
_GROQ_EP = "https://api.groq.com/openai/v1"
_COHERE_EP = "https://api.cohere.ai/compatibility/v1"
_CF_EP = "https://api.cloudflare.com/client/v4/accounts/acct/ai/v1"
_NIM_EP = "https://integrate.api.nvidia.com/v1"


def _synth_slot(sid: str, prov: str, ep: str, upstream: str) -> dict[str, Any]:
    return {
        "model_id": sid,
        "slot_kind": "concrete",
        "adapter_type": "openai_compatible",
        "provider": prov,
        "endpoint_url": ep,
        "upstream_model": upstream,
        "api_path": "/chat/completions",
        "max_output_tokens": 2048,
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "privacy_tier": "cloud_zero_retention",
        "status": "active",
    }


def _synth_quota_payload() -> dict[str, Any]:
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
                "provider_id": "synth_scarce",
                "tier": "free",
                "limit_scope": "per_model",
                "count_failed_requests_against_quota": True,
                "reset_timezone": "UTC",
                "account_windows": [],
                "model_default_windows": [
                    {
                        "window_name": "rpd",
                        "metric": "requests",
                        "limit": 20,
                        "reset_policy": "calendar_midnight_tz",
                        "timezone": "UTC",
                    }
                ],
                "status": "active",
            },
            {
                "provider_id": "synth_monthly",
                "tier": "trial",
                "limit_scope": "hybrid",
                "count_failed_requests_against_quota": False,
                "reset_timezone": "UTC",
                "account_windows": [
                    {
                        "window_name": "trial_monthly_calls",
                        "metric": "requests",
                        "limit": 1000,
                        "reset_policy": "calendar_month_utc",
                    }
                ],
                "model_default_windows": [],
                "status": "active",
            },
            {
                "provider_id": "synth_daily_high",
                "tier": "free",
                "limit_scope": "account_wide",
                "count_failed_requests_against_quota": False,
                "reset_timezone": "UTC",
                "account_windows": [
                    {
                        "window_name": "daily_calls",
                        "metric": "requests",
                        "limit": 10000,
                        "reset_policy": "calendar_midnight_tz",
                        "timezone": "UTC",
                    }
                ],
                "model_default_windows": [],
                "status": "active",
            },
            {
                "provider_id": "synth_rpm_only",
                "tier": "free",
                "limit_scope": "account_wide",
                "count_failed_requests_against_quota": False,
                "reset_timezone": "UTC",
                "account_windows": [
                    {
                        "window_name": "account_rpm",
                        "metric": "requests",
                        "limit": 40,
                        "reset_policy": "rolling_seconds",
                        "window_seconds": 60,
                    }
                ],
                "model_default_windows": [],
                "status": "active",
            },
        ],
    }


def _seed_dossier_db(db_path: Path, rows: list[tuple[str, str, str, str, int, float]]) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE v_model_behavior_dossier ("
            "slot_id TEXT, provider TEXT, upstream_model TEXT, "
            "canonical_lineage TEXT, trial_count INTEGER, pass_rate REAL)"
        )
        conn.executemany("INSERT INTO v_model_behavior_dossier VALUES (?, ?, ?, ?, ?, ?)", rows)
        conn.commit()
    finally:
        conn.close()


class TestDrainMultidimCalibrationBootstrapAndResetPacing(unittest.TestCase):
    """Anti-mock proofs for multi-dimension calibration, Layer 1 bootstrap, and Layer 2 pacing."""

    def _make_engine(self, clock_box: list[datetime]) -> UnifiedQuotaEngine:
        cat = load_provider_quotas_catalog(payload=_synth_quota_payload())
        store = RuntimeStateStore(db_path=":memory:")
        self.addCleanup(store.close)
        return UnifiedQuotaEngine(catalog=cat, store=store, clock=lambda: clock_box[0])

    def test_proof1_multidim_calibration_wiring_on_cataloged_slots_and_discovery_intact(
        self,
    ) -> None:
        cat_slot = _synth_slot("synth_groq_drafter", "groq", _GROQ_EP, "synth-org/synth-alpha-70b")
        checker_slot = _synth_slot(
            "synth_gem_checker", "google_gemini", _GEM_EP, "synth-alt/synth-beta-32b"
        )
        models = {"models": [cat_slot, checker_slot]}
        runner = build_default_drain_job_runner(
            mode="calibrate",
            models_catalog=models,
            preferred_secret_backend="local_env",
            trajectory_log_path=Path("ledger/synth_trace.jsonl"),
        )
        captured: list[dict[str, Any]] = []
        valid_params = set(inspect.signature(run_eval_sweep).parameters)

        def spy_sweep(**kw: Any) -> dict[str, Any]:
            self.assertTrue(
                set(kw).issubset(valid_params),
                f"unexpected kwargs for run_eval_sweep: {set(kw) - valid_params}",
            )
            captured.append(dict(kw))
            if kw.get("explicit_slots") == ["synth_empty_slot"]:
                return {"runs": []}
            return {
                "runs": [
                    {
                        "status": "ok",
                        "infra_fault": False,
                        "benchmark_passed": True,
                        "total_tokens": 120,
                        "estimated_cost_usd": 0.0,
                    },
                    {
                        "status": "ok",
                        "infra_fault": False,
                        "benchmark_passed": True,
                        "total_tokens": 80,
                        "estimated_cost_usd": 0.0,
                    },
                ]
            }

        cataloged_item = {
            "slot_id": "synth_groq_drafter",
            "provider": "groq",
            "upstream_model": "synth-org/synth-alpha-70b",
            "checker_slot_id": "synth_gem_checker",
        }
        discovered_item = {
            "slot_id": "synth_groq_drafter",
            "provider": "groq",
            "upstream_model": "synth-org/synth-gamma-14b",
            "upstream_model_override": "synth-org/synth-gamma-14b",
            "checker_slot_id": "synth_gem_checker",
            "is_discovered_candidate": True,
            "funnel_stage": "screen",
        }
        empty_item = {
            "slot_id": "synth_empty_slot",
            "provider": "groq",
            "upstream_model": "synth-org/synth-empty",
            "checker_slot_id": None,
        }
        with patch("adapters.eval_sweep.run_eval_sweep", side_effect=spy_sweep):
            res_cat = runner(cataloged_item)
            res_disc = runner(discovered_item)
            res_empty = runner(empty_item)

        self.assertEqual(len(captured), 3)
        cat_kw = captured[0]
        expected_cat_kw = {
            "explicit_slots": ["synth_groq_drafter"],
            "checker_slot_id": "synth_gem_checker",
            "include_roles": True,
            "include_skills": True,
            "include_formats": True,
            "include_reviewer_canaries": True,
            "targeting": "coverage",
            "benchmark": True,
            "split": "all",
            "passes": 1,
            "max_concurrency": 1,
            "max_cases": 1,
            "preferred_secret_backend": "local_env",
            "trajectory_log_path": Path("ledger/synth_trace.jsonl"),
        }
        for key, expected in expected_cat_kw.items():
            self.assertEqual(cat_kw[key], expected, f"mismatch on {key}")
        self.assertIs(cat_kw["models_catalog"], models)
        self.assertEqual(
            (res_cat["succeeded"], res_cat["already_recorded"], res_cat["trials_recorded"]),
            (True, True, 2),
        )
        self.assertEqual(res_cat["total_tokens"], 200)

        # Discovered candidate stays routed through run_discovered_calibrate_funnel unchanged.
        disc_kw = captured[1]
        self.assertEqual(
            (
                disc_kw["explicit_slots"],
                disc_kw["variants"],
                disc_kw["checker_slot_id"],
                disc_kw["split"],
                disc_kw["max_cases"],
            ),
            ([], ["synth_groq_drafter=synth-org/synth-gamma-14b"], "synth_gem_checker", "dev", 2),
        )
        self.assertNotIn("include_roles", disc_kw)
        self.assertNotIn("include_reviewer_canaries", disc_kw)
        self.assertEqual((res_disc["succeeded"], res_disc["funnel_stage"]), (True, "screen"))

        # Empty runs remain clean without crashing.
        self.assertEqual(
            (
                res_empty["succeeded"],
                res_empty["status_code"],
                res_empty["trials_recorded"],
                res_empty["already_recorded"],
            ),
            (False, 503, 0, True),
        )

    def test_proof2_layer1_activation_bootstrap_on_scarce_rpd(self) -> None:
        # Start at 06:00 UTC -> UTC midnight reset is 18h away (outside 2h Wave 1 window).
        now = datetime(2026, 4, 10, 6, 0, 0, tzinfo=UTC)
        clock = [now]
        eng = self._make_engine(clock)
        models = {
            "models": [
                _synth_slot(
                    "synth_untested_slot",
                    "synth_scarce",
                    "https://scarce.synth.invalid/v1",
                    "synth_untested",
                ),
                _synth_slot(
                    "synth_verified_slot",
                    "synth_scarce",
                    "https://scarce.synth.invalid/v1",
                    "synth_verified",
                ),
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "eval_warehouse.sqlite"
            _seed_dossier_db(
                db_path,
                [
                    ("synth_untested_slot", "synth_scarce", "synth_untested", "synth_u", 1, 1.0),
                    ("synth_verified_slot", "synth_scarce", "synth_verified", "synth_v", 3, 1.0),
                ],
            )
            plan = build_drain_plan(
                eng,
                models,
                mode="calibrate",
                started_at_utc=now,
                ends_at_utc=now + timedelta(hours=2),
                wake_buffer_minutes=0,
                include_discovered_candidates=False,
                analytics_db_path=db_path,
            )
            self.assertEqual(plan["expiring_first_wave"], [])
            std = plan["standard_cloud_wave"]
            self.assertEqual([r["slot_id"] for r in std], ["synth_untested_slot"])
            self.assertEqual(std[0]["pacing_layer"], "activation_bootstrap")
            self.assertEqual(std[0]["session_budget_cap"], 2)
            self.assertEqual(plan["bootstrap_min_samples"], 3)

            # Plan formatter and Morning Brief surface pacing_layer and cap cleanly.
            rendered = format_drain_plan({"budget_plan": plan, "catalogs_mutated": False})
            self.assertIn("activation_bootstrap(cap=2)", rendered)
            brief_preview = format_morning_brief_markdown({"budget_plan": plan})
            self.assertIn("activation_bootstrap(cap=2)", brief_preview)

            dispatched: list[str] = []

            def runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
                dispatched.append(str(item["upstream_model"]))
                return {"succeeded": True, "status_code": 200, "trials_recorded": 1}

            summary = run_drain_session(
                eng,
                models,
                mode="calibrate",
                for_duration="2h",
                wake_buffer_minutes=0,
                reports_dir=root / "reports",
                job_runner=runner,
                warehouse_projector=lambda: {"rows_ingested": 2},
                include_discovered_candidates=False,
                analytics_db_path=db_path,
                max_iterations=10,
                now=now,
            )
            self.assertEqual(dispatched, ["synth_untested", "synth_untested"])
            self.assertEqual(summary["metrics"]["jobs_completed"], 2)
            self.assertFalse(summary["catalogs_mutated"])

    def test_proof3a_monthly_reset_proportional_pacing_and_override_flag(self) -> None:
        # April 2026 has 30 days. eff_stop at 2026-04-07T00:00:00Z = exact 6/30 (20%) elapsed.
        start = datetime(2026, 4, 6, 12, 0, 0, tzinfo=UTC)
        eff_stop = datetime(2026, 4, 7, 0, 0, 0, tzinfo=UTC)
        reset_may = datetime(2026, 5, 1, 0, 0, 0, tzinfo=UTC)
        dur = window_duration_seconds_for_reset("calendar_month_utc", reset_at_utc=reset_may)
        self.assertEqual(dur, 30 * 86400.0)
        frac, bud = compute_proportional_budget(
            limit_value=1000,
            used_value=100,
            reset_at_utc=reset_may,
            eff_stop_utc=eff_stop,
            window_duration_seconds=dur or 0.0,
        )
        self.assertAlmostEqual(frac, 0.2, places=6)
        self.assertEqual(bud, 100)

        models = {
            "models": [
                _synth_slot(
                    "synth_cohere_slot",
                    "synth_monthly",
                    _COHERE_EP,
                    "synth_monthly_chat",
                )
            ]
        }
        # (i) used=100 -> target_allowed=200 -> session_budget_cap=100.
        eng_100 = self._make_engine([start])
        row_100 = blank_window_row(
            "synth_monthly",
            "account",
            "synth_monthly",
            "trial_monthly_calls",
            limit=1000,
            now_iso=to_iso_utc(start) or "",
        )
        row_100["used_value"] = 100
        row_100["reset_at_utc"] = to_iso_utc(reset_may)
        eng_100.store.upsert_window(row_100)
        plan_100 = build_drain_plan(
            eng_100,
            models,
            mode="calibrate",
            started_at_utc=start,
            ends_at_utc=eff_stop,
            wake_buffer_minutes=0,
            include_discovered_candidates=False,
        )
        self.assertEqual(len(plan_100["standard_cloud_wave"]), 1)
        item_100 = plan_100["standard_cloud_wave"][0]
        self.assertEqual(item_100["pacing_layer"], "reset_proportional")
        self.assertEqual(item_100["session_budget_cap"], 100)

        # (ii) used=250 -> ahead of 20% pace (200) -> budget=0 (holds off by default).
        row_100["used_value"] = 250
        eng_100.store.upsert_window(row_100)
        plan_250 = build_drain_plan(
            eng_100,
            models,
            mode="calibrate",
            started_at_utc=start,
            ends_at_utc=eff_stop,
            wake_buffer_minutes=0,
            include_discovered_candidates=False,
        )
        self.assertEqual(plan_250["standard_cloud_wave"], [])

        # (iii) With ignore_proportional_pacing=True -> admitted without proportional hold-off.
        plan_ign = build_drain_plan(
            eng_100,
            models,
            mode="calibrate",
            started_at_utc=start,
            ends_at_utc=eff_stop,
            wake_buffer_minutes=0,
            ignore_proportional_pacing=True,
            include_discovered_candidates=False,
        )
        self.assertEqual(len(plan_ign["standard_cloud_wave"]), 1)
        self.assertEqual(plan_ign["standard_cloud_wave"][0]["pacing_layer"], "uncapped_override")
        self.assertIsNone(plan_ign["standard_cloud_wave"][0]["session_budget_cap"])

        # CLI flag parsing check for --ignore-proportional-pacing.
        parsed = build_unified_cli_parser().parse_args(
            ["drain", "--for", "8h", "--ignore-proportional-pacing", "--dry-run"]
        )
        self.assertTrue(parsed.ignore_proportional_pacing)

    def test_proof3b_cross_reset_nye_monthly_cap_and_exhausted_daily_wakeup(self) -> None:
        start = datetime(2026, 12, 31, 22, 0, 0, tzinfo=UTC)
        eff_stop = datetime(2027, 1, 1, 13, 0, 0, tzinfo=UTC)
        midnight = datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC)
        clock = [start]
        eng = self._make_engine(clock)

        # Monthly pool: limit=1000, used=995 (5 expiring Dec calls before 00:00Z).
        m_row = blank_window_row(
            "synth_monthly",
            "account",
            "synth_monthly",
            "trial_monthly_calls",
            limit=1000,
            now_iso=to_iso_utc(start) or "",
        )
        m_row["used_value"] = 995
        m_row["reset_at_utc"] = to_iso_utc(midnight)
        eng.store.upsert_window(m_row)

        # Exhausted daily pool: limit=10000, used=10000 (rem=0 at 22:00Z, resets at 00:00Z).
        d_row = blank_window_row(
            "synth_daily_high",
            "account",
            "synth_daily_high",
            "daily_calls",
            limit=10000,
            now_iso=to_iso_utc(start) or "",
        )
        d_row["used_value"] = 10000
        d_row["reset_at_utc"] = to_iso_utc(midnight)
        eng.store.upsert_window(d_row)

        models = {
            "models": [
                _synth_slot("synth_nye_monthly", "synth_monthly", _COHERE_EP, "synth_m_nye"),
                _synth_slot("synth_nye_daily", "synth_daily_high", _CF_EP, "synth_d_nye"),
            ]
        }

        plan = build_drain_plan(
            eng,
            models,
            mode="calibrate",
            started_at_utc=start,
            ends_at_utc=eff_stop,
            wake_buffer_minutes=0,
            use_post_reset_budget=True,
            include_discovered_candidates=False,
        )
        w1_by_id = {r["slot_id"]: r for r in plan["expiring_first_wave"]}
        self.assertEqual(set(w1_by_id), {"synth_nye_monthly", "synth_nye_daily"})
        self.assertEqual(w1_by_id["synth_nye_monthly"]["remaining_requests"], 5)
        self.assertEqual(w1_by_id["synth_nye_daily"]["remaining_requests"], 0)

        # Verify exact post-reset transition math for daily pool directly: floor(10000 * 13 / 24).
        daily_after = transition_item_after_reset(
            eng,
            w1_by_id["synth_nye_daily"],
            current=midnight,
            eff_stop=eff_stop,
            mode="calibrate",
            min_samples=3,
            ignore_proportional_pacing=False,
        )
        assert daily_after is not None
        self.assertEqual(daily_after["pacing_layer"], "reset_proportional")
        self.assertEqual(daily_after["session_budget_cap"], 5416)
        self.assertEqual(daily_after["reset_at_utc"], "2027-01-02T00:00:00Z")

        # Re-seed daily window back to exhausted pre-reset for full end-to-end cross-reset run.
        eng.store.upsert_window(d_row)

        pre_reset_calls: dict[str, int] = {"synth_m_nye": 0, "synth_d_nye": 0}
        post_reset_calls: dict[str, int] = {"synth_m_nye": 0, "synth_d_nye": 0}

        def nye_runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
            up = str(item["upstream_model"])
            bucket = pre_reset_calls if clock[0] < midnight else post_reset_calls
            bucket[up] += 1
            return {"succeeded": True, "status_code": 200, "trials_recorded": 1}

        def fake_sleeper(seconds: float) -> None:
            clock[0] = clock[0] + timedelta(seconds=seconds)

        with tempfile.TemporaryDirectory() as tmp:
            summary = run_drain_session(
                eng,
                models,
                mode="calibrate",
                for_duration="15h",
                wake_buffer_minutes=0,
                use_post_reset_budget=True,
                reports_dir=Path(tmp),
                job_runner=nye_runner,
                clock=lambda: clock[0],
                sleeper=fake_sleeper,
                warehouse_projector=lambda: {"rows_ingested": 60},
                include_discovered_candidates=False,
                max_iterations=60,
                max_parallel_lanes=1,
            )
            self.assertFalse(summary["catalogs_mutated"])
            # Pre-reset: monthly exhausted its 5 expiring Dec calls; daily waited (0 pre-reset).
            self.assertEqual(pre_reset_calls["synth_m_nye"], 5)
            self.assertEqual(pre_reset_calls["synth_d_nye"], 0)
            # Post-reset: monthly strictly capped at floor(1000 * 13 / 744) = 17 (never 1000!).
            self.assertEqual(post_reset_calls["synth_m_nye"], 17)
            # Exhausted daily pool woke up automatically after 00:00Z and ran remaining budget!
            self.assertEqual(post_reset_calls["synth_d_nye"], 38)
            self.assertTrue(summary["metrics"]["resets_crossed"])

    def test_proof3c_rpm_only_pool_and_unittest_warm_local_probe_guard(self) -> None:
        now = datetime(2026, 4, 10, 12, 0, 0, tzinfo=UTC)
        eng = self._make_engine([now])
        models = {
            "models": [
                _synth_slot("synth_nim_rpm", "synth_rpm_only", _NIM_EP, "synth_rpm_chat"),
            ]
        }
        plan = build_drain_plan(
            eng,
            models,
            mode="calibrate",
            started_at_utc=now,
            ends_at_utc=now + timedelta(hours=4),
            wake_buffer_minutes=0,
            include_discovered_candidates=False,
        )
        self.assertEqual(len(plan["standard_cloud_wave"]), 1)
        rpm_item = plan["standard_cloud_wave"][0]
        self.assertEqual(rpm_item["pacing_layer"], "rpm_only")
        self.assertIsNone(rpm_item["session_budget_cap"])

        # Safe unittest guard skips live HTTP localhost:11434 probing when probe_transport is None.
        lanes = [{"endpoint_url": "http://localhost:11434/v1", "upstream_model": "synth_loc_a"}]
        with patch("adapters.quota_engine.drain.helpers.probe_loaded_local_models") as spy_probe:
            self.assertEqual(_probe_warm_local_models(lanes, warm_local_models=None), [])
            spy_probe.assert_not_called()

        # Still honors explicit warm_local_models and explicit probe_transport.
        self.assertEqual(
            _probe_warm_local_models(lanes, warm_local_models=["synth_loc_a"]),
            ["synth_loc_a"],
        )

        def fake_probe(_u: str, _h: Mapping[str, str], _t: int) -> HttpTransportResponse:
            return HttpTransportResponse(200, json.dumps({"models": [{"name": "synth_loc_a"}]}), {})

        self.assertEqual(
            _probe_warm_local_models(lanes, warm_local_models=None, probe_transport=fake_probe),
            ["synth_loc_a"],
        )


if __name__ == "__main__":
    unittest.main()
