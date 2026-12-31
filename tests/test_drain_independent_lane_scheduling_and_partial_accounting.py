"""Anti-mock behavioral proofs for Issue #215 independent per-lane drain & partial accounting."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.onboarding_parts.provider_cache import save_provider_models_cache
from adapters.quota_engine.catalog import load_provider_quotas_catalog
from adapters.quota_engine.drain.funnel import (
    DrainWaveState,
    _summarize_funnel_runs,
    finalize_drain_metrics,
)
from adapters.quota_engine.drain.modes import format_morning_brief_markdown
from adapters.quota_engine.drain.planner import build_drain_plan, run_drain_session
from adapters.quota_engine.drain.runner import execute_drain_waves
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_engine.sqlite_store import RuntimeStateStore

_CF_EP = "https://api.cloudflare.com/client/v4/accounts/acct/ai/v1"
_GROQ_EP = "https://api.groq.com/openai/v1"
_LOCAL_EP = "http://localhost:11434/v1"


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
        "privacy_tier": "local_only" if prov == "local_gpu" else "cloud_zero_retention",
        "status": "active",
    }


def _seed_cf_discovery_cache(root: Path, models: list[str]) -> tuple[Path, Path]:
    cache_path = root / "provider_models_cache.json"
    ret_path = root / "models_retired.json"
    ret_path.write_text(json.dumps({"retired_models": []}), encoding="utf-8")
    save_provider_models_cache(
        cache_path,
        {
            "version": 1,
            "ttl_seconds": 86400,
            "providers": {
                f"cloudflare_workers_ai|{_CF_EP}": {
                    "provider": "cloudflare_workers_ai",
                    "endpoint_url": _CF_EP,
                    "reachable": True,
                    "discovered_models": models,
                }
            },
        },
    )
    return cache_path, ret_path


class TestDrainIndependentLaneSchedulingAndPartialAccounting(unittest.TestCase):
    """Prove non-blocking per-lane concurrency, clean cutoff/Ctrl+C, and partial-run accounting."""

    def _mem_engine(self, now: datetime) -> UnifiedQuotaEngine:
        eng = UnifiedQuotaEngine(
            catalog=load_provider_quotas_catalog(),
            store=RuntimeStateStore(db_path=":memory:"),
            clock=lambda: now,
        )
        self.addCleanup(eng.store.close)
        return eng

    def test_proof1_non_blocking_per_lane_concurrency_and_serialized_local_gpu(self) -> None:
        now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
        eng = self._mem_engine(now)
        models = {
            "models": [
                _synth_slot("synth_loc_a", "local_gpu", _LOCAL_EP, "synth_loc_model_a"),
                _synth_slot("synth_loc_b", "local_gpu", _LOCAL_EP, "synth_loc_model_b"),
                _synth_slot("synth_cf_base", "cloudflare_workers_ai", _CF_EP, "synth_cf_m0"),
            ]
        }

        local_started = threading.Event()
        release_local = threading.Event()
        local_finished = threading.Event()
        self.addCleanup(release_local.set)

        guard = threading.Lock()
        state: dict[str, Any] = {
            "local_in_flight": 0,
            "max_local_concurrent": 0,
            "local_released_ok": False,
            "fast_completed_before_release": [],
            "local_blocked_after_3_fast": False,
        }

        expected_fast_before_release = 3

        def runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
            prov = str(item["provider"])
            up = str(item["upstream_model"])
            if prov == "local_gpu":
                with guard:
                    state["local_in_flight"] += 1
                    state["max_local_concurrent"] = max(
                        state["max_local_concurrent"], state["local_in_flight"]
                    )
                local_started.set()
                released = release_local.wait(timeout=5.0)
                with guard:
                    state["local_released_ok"] = released
                    state["local_in_flight"] -= 1
                local_finished.set()
                return {"succeeded": True, "status_code": 200, "trials_recorded": 1}

            # Ensure slow local_gpu job is actively in flight while fast cloud advances.
            local_started.wait(timeout=2.0)
            with guard:
                if len(state["fast_completed_before_release"]) == expected_fast_before_release:
                    # 3 prior fast cloud jobs have already completed & been harvested!
                    state["local_blocked_after_3_fast"] = not local_finished.is_set()
                    release_local.set()
                elif not local_finished.is_set():
                    state["fast_completed_before_release"].append(up)
            return {
                "succeeded": True,
                "screen_passed": True,
                "benchmark_passed": True,
                "status_code": 200,
                "trials_recorded": 1,
            }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_path, ret_path = _seed_cf_discovery_cache(
                root, ["synth_cf_m0", "synth_cf_m1", "synth_cf_m2"]
            )
            summary = run_drain_session(
                eng,
                models,
                mode="calibrate",
                for_duration="2h",
                reports_dir=root / "reports",
                job_runner=runner,
                warehouse_projector=lambda: {"rows_ingested": 5},
                provider_cache_path=cache_path,
                retired_models_path=ret_path,
                max_iterations=5,
                max_parallel_lanes=3,
                now=now,
            )

        self.assertEqual(summary["status"], "completed")
        self.assertFalse(summary["catalogs_mutated"])
        self.assertEqual(summary["metrics"]["jobs_completed"], 5)
        self.assertTrue(state["local_released_ok"])
        self.assertTrue(state["local_blocked_after_3_fast"])
        self.assertEqual(state["max_local_concurrent"], 1)
        self.assertEqual(len(state["fast_completed_before_release"]), 3)
        self.assertEqual(
            set(state["fast_completed_before_release"]),
            {"synth_cf_m0", "synth_cf_m1", "synth_cf_m2"},
        )

    def test_proof2a_max_iterations_caps_concurrent_dispatches_without_overdispatch(self) -> None:
        now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
        eng = self._mem_engine(now)
        models = {
            "models": [
                _synth_slot("synth_loc_p2", "local_gpu", _LOCAL_EP, "synth_loc_p2_m"),
                _synth_slot("synth_groq_a", "groq", _GROQ_EP, "synth_groq_p2_a"),
                _synth_slot("synth_groq_b", "groq", _GROQ_EP, "synth_groq_p2_b"),
            ]
        }
        dispatched_lock = threading.Lock()
        total_invocations = {"count": 0}

        def capped_runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
            if item["provider"] == "local_gpu":
                time.sleep(0.01)
            with dispatched_lock:
                total_invocations["count"] += 1
            return {"succeeded": True, "status_code": 200, "trials_recorded": 1}

        with tempfile.TemporaryDirectory() as tmp:
            summary_cap = run_drain_session(
                eng,
                models,
                mode="calibrate",
                for_duration="2h",
                reports_dir=Path(tmp) / "cap_reports",
                job_runner=capped_runner,
                warehouse_projector=lambda: {"rows_ingested": 5},
                include_discovered_candidates=False,
                max_iterations=5,
                max_parallel_lanes=3,
                now=now,
            )
        self.assertEqual(total_invocations["count"], 5)
        self.assertEqual(summary_cap["metrics"]["jobs_completed"], 5)
        self.assertFalse(summary_cap["catalogs_mutated"])

    def test_proof2b_keyboard_interrupt_preserves_fast_jobs_and_projects_warehouse(self) -> None:
        now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
        eng_int = self._mem_engine(now)
        models_int = {
            "models": [
                _synth_slot("synth_loc_blk", "local_gpu", _LOCAL_EP, "synth_loc_blk_m"),
                _synth_slot("synth_cf_fast", "cloudflare_workers_ai", _CF_EP, "synth_cf_fast_m"),
            ]
        }
        local_started = threading.Event()
        release_local = threading.Event()
        local_finished = threading.Event()
        self.addCleanup(release_local.set)
        fast_calls = {"n": 0}
        proj_calls = {"n": 0}
        fast_before_interrupt = 2

        def interrupt_runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
            if item["provider"] == "local_gpu":
                local_started.set()
                release_local.wait(timeout=5.0)
                local_finished.set()
                return {"succeeded": True, "status_code": 200, "trials_recorded": 1}
            local_started.wait(timeout=2.0)
            fast_calls["n"] += 1
            if fast_calls["n"] <= fast_before_interrupt:
                return {"succeeded": True, "status_code": 200, "trials_recorded": 1}
            raise KeyboardInterrupt

        def spy_projector() -> Mapping[str, Any]:
            proj_calls["n"] += 1
            return {"rows_ingested": 2}

        with tempfile.TemporaryDirectory() as tmp:
            summary_int = run_drain_session(
                eng_int,
                models_int,
                mode="calibrate",
                for_duration="2h",
                reports_dir=Path(tmp) / "int_reports",
                job_runner=interrupt_runner,
                warehouse_projector=spy_projector,
                include_discovered_candidates=False,
                max_parallel_lanes=3,
                now=now,
            )
            local_finished_at_return = local_finished.is_set()
            release_local.set()
            brief = Path(summary_int["morning_brief_path"]).read_text(encoding="utf-8")

        self.assertFalse(local_finished_at_return)
        self.assertEqual(summary_int["status"], "interrupted")
        self.assertFalse(summary_int["catalogs_mutated"])
        m = summary_int["metrics"]
        self.assertTrue(m["interrupted"])
        self.assertEqual(m["jobs_completed"], 2)
        self.assertEqual(m["calls_by_provider"]["cloudflare_workers_ai"], 2)
        self.assertEqual(m["warehouse_trials_projected"], 2)
        self.assertEqual(proj_calls["n"], 1)
        self.assertIsNone(eng_int.store.get_active_drain_session())
        self.assertIn("**Status**: `interrupted`", brief)
        self.assertIn("**Jobs Completed**: `2`", brief)

    @staticmethod
    def _mixed_503_funnel_result() -> dict[str, Any]:
        return _summarize_funnel_runs(
            [
                {
                    "status": "ok",
                    "infra_fault": False,
                    "benchmark_passed": True,
                    "total_tokens": 120,
                    "estimated_cost_usd": 0.0042,
                },
                {
                    "status": "error",
                    "infra_fault": True,
                    "benchmark_passed": None,
                    "total_tokens": 0,
                    "estimated_cost_usd": 0.0,
                },
            ],
            "screen",
        )

    def test_proof3a_partial_run_state_projection_and_retryability(self) -> None:
        mixed_res = self._mixed_503_funnel_result()
        self.assertFalse(mixed_res["succeeded"])
        self.assertEqual(mixed_res["trials_recorded"], 2)
        self.assertAlmostEqual(mixed_res["cost_usd"], 0.0042)

        cand_item = {
            "slot_id": "synth_cf_p3",
            "provider": "cloudflare_workers_ai",
            "upstream_model": "synth_cf_partial_cand",
            "lane_key": "cloudflare_workers_ai",
            "is_discovered_candidate": True,
            "funnel_stage": "screen",
        }
        wstate = DrainWaveState()
        wstate.note(cand_item, "failed", mixed_res["cost_usd"], mixed_res, rw_suite_count=2)
        self.assertEqual(wstate.done, 0)
        self.assertEqual(wstate.cal_trials, 2)
        self.assertEqual(wstate.by_prov, {"cloudflare_workers_ai": 2})
        self.assertEqual(wstate.by_model, {"cloudflare_workers_ai:synth_cf_partial_cand": 2})
        self.assertAlmostEqual(wstate.spent, 0.0042)
        self.assertNotIn("cloudflare_workers_ai:synth_cf_partial_cand", wstate.funnel.fast_failed)
        self.assertNotIn("cloudflare_workers_ai:synth_cf_partial_cand", wstate.funnel.evaluated)
        retry_prep = wstate.funnel.prepare_item(
            cand_item, "cloudflare_workers_ai:synth_cf_partial_cand", ("rw_suite_1",)
        )
        self.assertIsNotNone(retry_prep)
        assert retry_prep is not None
        self.assertEqual(retry_prep["funnel_stage"], "screen")

        # finalize_drain_metrics triggers warehouse projection strictly because cal_trials > 0.
        proj_invocations = {"n": 0}

        def real_projector_spy(**_kw: Any) -> int:
            proj_invocations["n"] += 1
            return 2

        finalized = finalize_drain_metrics(
            {"mode": "calibrate"},
            wstate,
            interrupted=False,
            opts={},
            projector_fn=real_projector_spy,
        )
        self.assertEqual(proj_invocations["n"], 1)
        self.assertEqual(finalized["warehouse_trials_projected"], 2)
        self.assertEqual(finalized["jobs_completed"], 0)
        self.assertEqual(finalized["calls_by_provider"]["cloudflare_workers_ai"], 2)
        self.assertEqual(
            finalized["calls_by_model"]["cloudflare_workers_ai:synth_cf_partial_cand"], 2
        )

        # Halted run with trials_recorded > 0 also records live consumption without inflating done.
        wstate.note(cand_item, "halted", 0.001, {"trials_recorded": 1, "cost_usd": 0.001})
        self.assertEqual(wstate.done, 0)
        self.assertEqual(wstate.cal_trials, 3)
        self.assertEqual(wstate.by_prov["cloudflare_workers_ai"], 3)
        self.assertIn("cloudflare_workers_ai:synth_cf_partial_cand", wstate.halted)

    def test_proof3b_partial_run_morning_brief_calls_consumed_and_end_to_end_retry(self) -> None:
        now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
        eng = self._mem_engine(now)
        cf_base = _synth_slot("synth_cf_p3", "cloudflare_workers_ai", _CF_EP, "synth_cf_cat_p3")
        models = {"models": [cf_base]}
        mixed_res = self._mixed_503_funnel_result()
        c_key = "cloudflare_workers_ai:synth_cf_partial_cand"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_path, ret_path = _seed_cf_discovery_cache(
                root, ["synth_cf_cat_p3", "synth_cf_partial_cand"]
            )
            plan = build_drain_plan(
                eng,
                models,
                mode="calibrate",
                started_at_utc=now,
                ends_at_utc=now + timedelta(hours=2),
                provider_cache_path=cache_path,
                retired_models_path=ret_path,
            )
            disc_only = [
                r
                for r in (*plan["expiring_first_wave"], *plan["standard_cloud_wave"])
                if r.get("is_discovered_candidate")
            ]
            self.assertEqual(len(disc_only), 1)
            isolated_plan = {
                **plan,
                "expiring_first_wave": [],
                "standard_cloud_wave": disc_only,
                "local_lanes": [],
            }
            session = {
                "session_id": "drain_partial_proof3",
                "mode": "calibrate",
                "started_at_utc": plan["started_at_utc"],
                "ends_at_utc": plan["ends_at_utc"],
                "wake_buffer_seconds": 0,
                "use_post_reset_budget": False,
                "status": "running",
                "budget_plan": isolated_plan,
            }
            metrics_1 = execute_drain_waves(
                eng,
                isolated_plan,
                session,
                job_runner=lambda _item: mixed_res,
                max_iterations=1,
                max_parallel_lanes=1,
                warehouse_projector=lambda: {"rows_ingested": 2},
            )
            self.assertEqual(metrics_1["jobs_completed"], 0)
            self.assertEqual(metrics_1["calls_by_provider"], {"cloudflare_workers_ai": 2})
            self.assertEqual(metrics_1["calls_by_model"], {c_key: 2})
            self.assertEqual(metrics_1["warehouse_trials_projected"], 2)
            self.assertEqual(metrics_1["discovered_candidates_fast_failed"], [])
            partial_brief = format_morning_brief_markdown({**session, "metrics": metrics_1})
            self.assertIn("## Calls Consumed", partial_brief)
            self.assertIn("Provider `cloudflare_workers_ai`: `2` call(s)", partial_brief)
            self.assertIn(f"Model `{c_key}`: `2` call(s)", partial_brief)

            seen_stages: list[str] = []

            def retry_runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
                if item.get("is_discovered_candidate"):
                    seen_stages.append(str(item.get("funnel_stage") or "screen"))
                    if len(seen_stages) == 1:
                        return mixed_res
                    return {
                        "succeeded": True,
                        "screen_passed": True,
                        "benchmark_passed": True,
                        "status_code": 200,
                        "trials_recorded": 2,
                    }
                return {"succeeded": True, "status_code": 200, "trials_recorded": 1}

            summary = run_drain_session(
                eng,
                models,
                mode="calibrate",
                for_duration="2h",
                reports_dir=root / "reports",
                job_runner=retry_runner,
                warehouse_projector=lambda: {"rows_ingested": 5},
                provider_cache_path=cache_path,
                retired_models_path=ret_path,
                max_iterations=4,
                max_parallel_lanes=1,
                now=now,
            )
            brief = Path(summary["morning_brief_path"]).read_text(encoding="utf-8")

        self.assertFalse(summary["catalogs_mutated"])
        self.assertEqual(seen_stages[:2], ["screen", "screen"])
        self.assertIn(c_key, summary["metrics"]["calls_by_model"])
        self.assertGreaterEqual(summary["metrics"]["calls_by_model"][c_key], 4)
        self.assertIn("## Calls Consumed", brief)
        self.assertIn(f"Model `{c_key}`: `4` call(s)", brief)


if __name__ == "__main__":
    unittest.main()
