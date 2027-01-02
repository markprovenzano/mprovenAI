"""Anti-mock behavioral proofs for dynamic drain concurrency, graduation truth, and policy gate."""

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

from adapters.analytics_parts.project import project_eval_analytics
from adapters.drain.execution.funnel import query_drain_graduation_eligible
from adapters.drain.execution.runner import execute_drain_waves
from adapters.eval_parts.execution.job_guards import enrich_trajectory_for_case
from adapters.onboarding_parts.model_onboard_warehouse import (
    onboard_models_from_warehouse,
    read_warehouse_dossier_rows,
)
from adapters.quota_engine.catalog import load_provider_quotas_catalog
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_engine.sqlite_store import RuntimeStateStore

from mprovenAI.harness.code_check_rules.policy_cap_gate import uncataloged_policy_cap_check
from mprovenAI.harness.validate import load_schema, validate_payload


def _cloud_item(idx: int, *, wave: str = "standard", provider: str = "groq") -> dict[str, Any]:
    up = f"synth_model_{idx}"
    return {
        "slot_id": f"synth_slot_{idx}",
        "provider": provider,
        "upstream_model": up,
        "limit_scope": "per_model",
        "lane_key": f"{provider}:{up}",
        "remaining_requests": 100,
        "limit_requests": 100,
        "is_scarce_rpd": False,
        "reset_at_utc": None,
        "wave": wave,
    }


def _local_item(idx: int = 0) -> dict[str, Any]:
    return {
        "slot_id": f"synth_local_slot_{idx}",
        "provider": "local_gpu",
        "upstream_model": f"synth_local_model_{idx}",
        "lane_key": "local_gpu",
        "wave": "local",
    }


def _plan_and_session(
    now: datetime,
    *,
    expiring: list[dict[str, Any]] | None = None,
    standard: list[dict[str, Any]] | None = None,
    local: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    ends = now + timedelta(hours=2)
    plan: dict[str, Any] = {
        "mode": "calibrate",
        "started_at_utc": now.isoformat().replace("+00:00", "Z"),
        "ends_at_utc": ends.isoformat().replace("+00:00", "Z"),
        "effective_stop_utc": ends.isoformat().replace("+00:00", "Z"),
        "wake_buffer_minutes": 0,
        "use_post_reset_budget": False,
        "max_cost_usd": 0.0,
        "max_consecutive_infra_errors_per_model": 3,
        "expiring_first_wave": list(expiring or ()),
        "standard_cloud_wave": list(standard or ()),
        "local_lanes": list(local or ()),
    }
    session: dict[str, Any] = {
        "session_id": "drain_synth_proof",
        "mode": "calibrate",
        "started_at_utc": plan["started_at_utc"],
        "ends_at_utc": plan["ends_at_utc"],
        "wake_buffer_seconds": 0,
        "use_post_reset_budget": False,
        "status": "running",
        "budget_plan": plan,
    }
    return plan, session


def _write_minimal_graduation_workspace(ws: Path) -> None:
    cat = ws / "catalogs"
    cat.mkdir(parents=True, exist_ok=True)
    (cat / "eval_benchmarks.json").write_text(
        json.dumps(
            {
                "local_roster_hygiene_policy": {
                    "min_samples_for_advisory": 3,
                    "weak_pass_rate_ceiling": 0.65,
                    "high_pass_keep_floor": 0.85,
                    "slow_warm_p50_ms_ceiling": 12000,
                    "keep_top_n_fast_reliable": 2,
                },
                "suites": [],
                "cases": [],
            }
        ),
        encoding="utf-8",
    )
    (cat / "models.json").write_text(json.dumps({"models": []}), encoding="utf-8")
    (cat / "models_retired.json").write_text(json.dumps({"retired_models": []}), encoding="utf-8")
    (cat / "onboarding_profiles.json").write_text(json.dumps({"profiles": []}), encoding="utf-8")
    (cat / "telemetry.json").write_text(json.dumps({"telemetry": []}), encoding="utf-8")


class TestDrainDynamicConcurrencyGraduationTruthAndPolicyGate(unittest.TestCase):
    """Anti-mock behavioral proofs for Issues #220, #222, and strengthened policy_cap_gate."""

    def _mem_engine(self, now: datetime) -> UnifiedQuotaEngine:
        eng = UnifiedQuotaEngine(
            catalog=load_provider_quotas_catalog(),
            store=RuntimeStateStore(db_path=":memory:"),
            clock=lambda: now,
        )
        self.addCleanup(eng.store.close)
        return eng

    def test_proof1a_dynamic_default_worker_sizing_launches_all_7_lanes_simultaneously(
        self,
    ) -> None:
        now = datetime(2026, 12, 31, 0, 0, 0, tzinfo=UTC)
        eng = self._mem_engine(now)
        plan, session = _plan_and_session(
            now,
            expiring=[_cloud_item(0, wave="expiring_first"), _cloud_item(1, wave="expiring_first")],
            standard=[_cloud_item(i, wave="standard") for i in range(2, 6)],
            local=[_local_item(0)],
        )
        barrier = threading.Barrier(7, timeout=5.0)
        seen_lock = threading.Lock()
        seen_lanes: set[str] = set()

        def runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
            with seen_lock:
                seen_lanes.add(str(item["lane_key"]))
            barrier.wait()
            return {"succeeded": True, "status_code": 200, "trials_recorded": 1}

        metrics = execute_drain_waves(
            eng,
            plan,
            session,
            job_runner=runner,
            max_iterations=7,
            max_parallel_lanes=None,
            warehouse_projector=lambda: {"rows_ingested": 7},
        )
        self.assertEqual(metrics["jobs_completed"], 7)
        self.assertEqual(len(seen_lanes), 7)
        self.assertIn("local_gpu", seen_lanes)

    def test_proof1b_tight_explicit_cap_rotates_fairly_without_starving_tail_or_local_gpu(
        self,
    ) -> None:
        now = datetime(2026, 12, 31, 0, 0, 0, tzinfo=UTC)
        eng = self._mem_engine(now)
        cloud_items = [_cloud_item(i, wave="standard") for i in range(6)]
        plan, session = _plan_and_session(
            now,
            standard=cloud_items,
            local=[_local_item(0), _local_item(1)],
        )
        guard = threading.Lock()
        counts: dict[str, int] = {}
        local_active = {"cur": 0, "max": 0}

        def runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
            lane = str(item["lane_key"])
            if lane == "local_gpu":
                with guard:
                    local_active["cur"] += 1
                    local_active["max"] = max(local_active["max"], local_active["cur"])
                time.sleep(0.01)
                with guard:
                    local_active["cur"] -= 1
                    counts[lane] = counts.get(lane, 0) + 1
            else:
                time.sleep(0.002)
                with guard:
                    counts[lane] = counts.get(lane, 0) + 1
            return {"succeeded": True, "status_code": 200, "trials_recorded": 1}

        metrics = execute_drain_waves(
            eng,
            plan,
            session,
            job_runner=runner,
            max_iterations=14,
            max_parallel_lanes=3,
            warehouse_projector=lambda: {"rows_ingested": 14},
        )
        self.assertEqual(metrics["jobs_completed"], 14)
        self.assertEqual(local_active["max"], 1)
        self.assertGreaterEqual(counts.get("local_gpu", 0), 1)
        for item in cloud_items:
            self.assertGreaterEqual(
                counts.get(str(item["lane_key"]), 0),
                1,
                f"lane {item['lane_key']} was starved under explicit cap",
            )

    def test_proof2a_wave2_idle_slot_backfill_and_expiring_priority_when_cap_is_one(
        self,
    ) -> None:
        now = datetime(2026, 12, 31, 0, 0, 0, tzinfo=UTC)
        eng = self._mem_engine(now)
        exp_item = _cloud_item(0, wave="expiring_first")
        std_item = _cloud_item(1, wave="standard")
        plan, session = _plan_and_session(now, expiring=[exp_item], standard=[std_item])

        exp_started = threading.Event()
        release_exp = threading.Event()
        exp_finished = threading.Event()
        self.addCleanup(release_exp.set)
        guard = threading.Lock()
        std_during_exp = {"count": 0}
        target_std_before_release = 3

        def backfill_runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
            if item["lane_key"] == exp_item["lane_key"]:
                exp_started.set()
                release_exp.wait(timeout=5.0)
                exp_finished.set()
                return {"succeeded": True, "status_code": 200, "trials_recorded": 1}
            exp_started.wait(timeout=3.0)
            with guard:
                if not exp_finished.is_set():
                    std_during_exp["count"] += 1
                if std_during_exp["count"] >= target_std_before_release:
                    release_exp.set()
            return {"succeeded": True, "status_code": 200, "trials_recorded": 1}

        metrics = execute_drain_waves(
            eng,
            plan,
            session,
            job_runner=backfill_runner,
            max_iterations=4,
            max_parallel_lanes=None,
            warehouse_projector=lambda: {"rows_ingested": 4},
        )
        self.assertEqual(metrics["jobs_completed"], 4)
        self.assertGreaterEqual(std_during_exp["count"], target_std_before_release)

        # Verify expiring_first takes strict priority ahead of standard when cap == 1.
        eng_prio = self._mem_engine(now)
        picked_order: list[str] = []

        def prio_runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
            picked_order.append(str(item["lane_key"]))
            return {"succeeded": True, "status_code": 200, "trials_recorded": 1}

        prio_metrics = execute_drain_waves(
            eng_prio,
            plan,
            session,
            job_runner=prio_runner,
            max_iterations=1,
            max_parallel_lanes=1,
            warehouse_projector=lambda: {"rows_ingested": 1},
        )
        self.assertEqual(prio_metrics["jobs_completed"], 1)
        self.assertEqual(picked_order, [exp_item["lane_key"]])

    def test_proof2b_unhandled_worker_exception_tears_down_pool_without_blocking_on_local_gpu(
        self,
    ) -> None:
        now = datetime(2026, 12, 31, 0, 0, 0, tzinfo=UTC)
        eng = self._mem_engine(now)
        plan, session = _plan_and_session(
            now,
            standard=[_cloud_item(0, wave="standard")],
            local=[_local_item(0)],
        )
        local_started = threading.Event()
        release_local = threading.Event()
        local_finished = threading.Event()
        self.addCleanup(release_local.set)

        def boom_runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
            if item["provider"] == "local_gpu":
                local_started.set()
                release_local.wait(timeout=10.0)
                local_finished.set()
                return {"succeeded": True, "status_code": 200, "trials_recorded": 1}
            local_started.wait(timeout=3.0)
            raise RuntimeError("boom")

        t0 = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, "boom"):
            execute_drain_waves(
                eng,
                plan,
                session,
                job_runner=boom_runner,
                max_parallel_lanes=None,
                warehouse_projector=lambda: {"rows_ingested": 0},
            )
        elapsed = time.monotonic() - t0
        self.assertFalse(local_finished.is_set())
        self.assertLess(elapsed, 2.5)

    def test_proof3_warehouse_graduation_quality_truth_blocks_fast_failed_models(self) -> None:
        # First verify enrich_trajectory_for_case preserves benchmark_passed=False and validates.
        base_traj = {
            "harness_id": "dev",
            "step_name": "eval_screen_synth",
            "phase_before": "DRAFT_AND_CHECK",
            "phase_after": "REVIEWED",
            "status": "reviewed",
            "reward_signal": 0.5,
            "goal_complexity": "standard",
        }
        enriched = enrich_trajectory_for_case(
            base_traj,
            {"case_id": "synth_screen_case"},
            {"benchmark_passed": False, "screen_passed": False},
        )
        self.assertIs(enriched["benchmark_passed"], False)
        self.assertIs(enriched["screen_passed"], False)
        schema = load_schema(Path("catalogs/schemas/rl_trajectory_record.json"))
        self.assertEqual(validate_payload(enriched, schema), [])

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            _write_minimal_graduation_workspace(ws)
            trace_file = ws / "eval_traces.jsonl"
            db_path = ws / "eval_warehouse.sqlite"

            records: list[dict[str, Any]] = []
            for idx in range(1, 4):
                # (a) synth_cf_fast_fail: HTTP 200 / status="ok", but benchmark_passed=False.
                records.append(
                    {
                        "episode_id": f"synth_ep_fail_{idx}",
                        "trial_index": idx,
                        "timestamp_utc": f"2026-12-31T00:0{idx}:00Z",
                        "selected_model_id": "synth_cf_slot_base",
                        "provider": "cloudflare_workers_ai",
                        "upstream_model": "synth_cf_fast_fail",
                        "status": "ok",
                        "benchmark_passed": False,
                        "checker_evaluation": {
                            "agreement_status": "agreed",
                            "gate_passed": True,
                        },
                        "case_id": f"synth_case_{idx}",
                        "suite_id": "schema_compliance",
                        "split": "dev",
                        "latency_ms": 420,
                        "input_tokens": 100,
                        "output_tokens": 50,
                        "estimated_cost_usd": 0.0,
                    }
                )
                # (b) synth_cf_gate_fail: HTTP 200 / status="ok", but gate_passed=False.
                records.append(
                    {
                        "episode_id": f"synth_ep_gate_fail_{idx}",
                        "trial_index": idx,
                        "timestamp_utc": f"2026-12-31T00:1{idx}:00Z",
                        "selected_model_id": "synth_cf_slot_base",
                        "provider": "cloudflare_workers_ai",
                        "upstream_model": "synth_cf_gate_fail",
                        "status": "ok",
                        "gate_passed": False,
                        "case_id": f"synth_case_{idx}",
                        "suite_id": "schema_compliance",
                        "split": "dev",
                        "latency_ms": 400,
                        "input_tokens": 100,
                        "output_tokens": 50,
                        "estimated_cost_usd": 0.0,
                    }
                )
                # (c) synth_cf_real_pass: HTTP 200 / status="ok" and benchmark_passed=True.
                records.append(
                    {
                        "episode_id": f"synth_ep_pass_{idx}",
                        "trial_index": idx,
                        "timestamp_utc": f"2026-12-31T00:2{idx}:00Z",
                        "selected_model_id": "synth_cf_slot_base",
                        "provider": "cloudflare_workers_ai",
                        "upstream_model": "synth_cf_real_pass",
                        "status": "ok",
                        "benchmark_passed": True,
                        "checker_evaluation": {
                            "agreement_status": "agreed",
                            "gate_passed": True,
                        },
                        "case_id": f"synth_case_{idx}",
                        "suite_id": "schema_compliance",
                        "split": "dev",
                        "latency_ms": 380,
                        "input_tokens": 100,
                        "output_tokens": 60,
                        "estimated_cost_usd": 0.0,
                    }
                )
            trace_file.write_text(
                "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
            )
            proj = project_eval_analytics(
                trajectory_input=trace_file,
                analytics_db=db_path,
                catalogs_dir=ws / "catalogs",
            )
            self.assertEqual(proj["rows_ingested"], 9)
            self.assertFalse(proj["catalogs_mutated"])

            dossier = {r["upstream_model"]: r for r in read_warehouse_dossier_rows(db_path)}
            self.assertEqual(dossier["synth_cf_fast_fail"]["sample_count"], 3)
            self.assertEqual(dossier["synth_cf_fast_fail"]["pass_rate"], 0.0)
            self.assertEqual(dossier["synth_cf_gate_fail"]["sample_count"], 3)
            self.assertEqual(dossier["synth_cf_gate_fail"]["pass_rate"], 0.0)
            self.assertEqual(dossier["synth_cf_real_pass"]["sample_count"], 3)
            self.assertEqual(dossier["synth_cf_real_pass"]["pass_rate"], 1.0)

            cache = {
                "version": 1,
                "ttl_seconds": 86400,
                "providers": {
                    "cloudflare_workers_ai|https://api.cloudflare.com/client/v4/accounts/a/ai/v1": {
                        "provider": "cloudflare_workers_ai",
                        "reachable": True,
                        "discovered_models": [
                            "synth_cf_fast_fail",
                            "synth_cf_gate_fail",
                            "synth_cf_real_pass",
                        ],
                    }
                },
            }
            cache_path = ws / "provider_models_cache.json"
            cache_path.write_text(json.dumps(cache), encoding="utf-8")

            onboard_rep = onboard_models_from_warehouse(
                workspace_root=ws,
                analytics_db_path=db_path,
                provider_models_cache_path=cache_path,
                apply=False,
            )
            self.assertFalse(onboard_rep["catalogs_mutated"])
            onboard_models = [c["upstream_model"] for c in onboard_rep["candidates"]]
            self.assertEqual(onboard_models, ["synth_cf_real_pass"])

            brief_grad = query_drain_graduation_eligible(
                workspace_root=ws,
                analytics_db_path=db_path,
                provider_cache_path=cache_path,
            )
            brief_models = [g["upstream_model"] for g in brief_grad]
            self.assertEqual(brief_models, ["synth_cf_real_pass"])
            self.assertEqual(brief_grad[0]["pass_rate"], 1.0)

    def test_proof4_strengthened_policy_cap_gate_blocks_inline_caps_and_allows_dynamic_code(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drain_dir = root / "adapters" / "quota_engine" / "drain"
            drain_dir.mkdir(parents=True)
            onboard_dir = root / "adapters" / "onboarding_parts"
            onboard_dir.mkdir(parents=True)

            bad_drain = drain_dir / "synth_bad_drain.py"
            bad_drain.write_text(
                "\n".join(
                    [
                        "DEFAULT_MAX_CONCURRENCY = 4",
                        "def run(max_parallel_lanes: int = 4, opts: dict | None = None) -> int:",
                        "    max_workers = 8",
                        "    lanes = (opts or {}).get('max_parallel_lanes') or 4",
                        "    return max(max_parallel_lanes, max_workers, lanes)",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            bad_onboard = onboard_dir / "synth_bad_onboard.py"
            bad_onboard.write_text(
                "def floors(policy: dict) -> tuple[int, float]:\n"
                "    return (policy.get('min_samples_for_advisory') or 3, "
                "policy.get('high_pass_keep_floor', 0.85))\n",
                encoding="utf-8",
            )
            hits = uncataloged_policy_cap_check([bad_drain, bad_onboard], base_dir=root)
            joined = "\n".join(hits)
            self.assertIn("DEFAULT_MAX_CONCURRENCY", joined)
            self.assertIn("max_parallel_lanes", joined)
            self.assertIn("max_workers", joined)
            self.assertIn("min_samples_for_advisory", joined)
            self.assertIn("high_pass_keep_floor", joined)
            self.assertGreaterEqual(len(hits), 5)

            good_drain = drain_dir / "synth_good_drain.py"
            good_drain.write_text(
                "def compute_workers(cloud_lanes: list[str], has_local: bool, "
                "max_parallel_lanes: int | None = None) -> int:\n"
                "    if max_parallel_lanes is not None and max_parallel_lanes > 0:\n"
                "        return max_parallel_lanes\n"
                "    return max(1, len(set(cloud_lanes)) + (1 if has_local else 0))\n",
                encoding="utf-8",
            )
            good_onboard = onboard_dir / "synth_good_onboard.py"
            good_onboard.write_text(
                "def floors(policy: dict) -> tuple[int, float]:\n"
                "    return int(policy['min_samples_for_advisory']), "
                "float(policy['high_pass_keep_floor'])\n",
                encoding="utf-8",
            )
            self.assertEqual(
                uncataloged_policy_cap_check([good_drain, good_onboard], base_dir=root), []
            )


if __name__ == "__main__":
    unittest.main()
