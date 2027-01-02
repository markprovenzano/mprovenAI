"""Anti-mock proofs for warm local blocks, warehouse truth, batch shards, and taxonomy."""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import unittest
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.analytics_parts.project import project_eval_analytics
from adapters.drain.execution.runner import execute_drain_waves
from adapters.eval_parts.faults.failure_reasons import (
    classify_concrete_failure_reason,
    fault_and_quarantine_findings,
)
from adapters.eval_parts.scoring.digest import digest_trajectory_jsonl
from adapters.eval_parts.scoring.metrics import extract_run_metric, trajectory_to_run_record
from adapters.eval_parts.scoring.taxonomy import build_failure_taxonomy
from adapters.onboarding_parts.model_onboard_warehouse import (
    onboard_models_from_warehouse,
    read_warehouse_dossier_rows,
)
from adapters.quota_engine.catalog import load_provider_quotas_catalog
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_engine.sqlite_store import RuntimeStateStore
from adapters.quota_parts.admission_policy import is_billing_exhaustion_error
from adapters.transport import HttpTransportResponse

from mprovenAI.harness.catalog_hygiene import (
    audit_catalog_hygiene,
    iter_catalog_source_files,
    validate_catalog_normalization,
)
from mprovenAI.harness.catalog_hygiene_checks.line_ratchet import catalog_line_cap_check


def _local_lane(idx: int, name: str) -> dict[str, Any]:
    return {
        "slot_id": f"synth_local_slot_{idx}",
        "provider": "local_gpu",
        "upstream_model": name,
        "endpoint_url": "http://localhost:11434/v1",
        "lane_key": "local_gpu",
        "wave": "local",
    }


def _drain_plan(
    start: datetime,
    end: datetime | None,
    local_lanes: list[dict[str, Any]],
    *,
    max_err: int = 3,
) -> tuple[dict[str, Any], dict[str, Any]]:
    iso = lambda dt: dt.isoformat().replace("+00:00", "Z") if dt is not None else None  # noqa: E731
    plan: dict[str, Any] = {
        "mode": "calibrate",
        "started_at_utc": iso(start),
        "ends_at_utc": iso(end),
        "effective_stop_utc": iso(end),
        "wake_buffer_minutes": 0,
        "use_post_reset_budget": False,
        "max_cost_usd": 0.0,
        "max_consecutive_infra_errors_per_model": max_err,
        "expiring_first_wave": [],
        "standard_cloud_wave": [],
        "local_lanes": list(local_lanes),
    }
    session: dict[str, Any] = {
        "session_id": "drain_synth_warm_blocks",
        "mode": "calibrate",
        "started_at_utc": plan["started_at_utc"],
        "ends_at_utc": plan["ends_at_utc"],
        "wake_buffer_seconds": 0,
        "use_post_reset_budget": False,
        "status": "running",
        "budget_plan": plan,
    }
    return plan, session


def _count_switches(seq: list[str]) -> int:
    return sum(1 for a, b in zip(seq, seq[1:], strict=False) if a != b)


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


class TestDrainWarmBlocksWarehouseTruthAndBatchShards(unittest.TestCase):
    """Anti-mock behavioral proofs for Issues #229 and #231 using synthetic synth_* fixtures."""

    def _mem_engine(self, now: datetime) -> UnifiedQuotaEngine:
        eng = UnifiedQuotaEngine(
            catalog=load_provider_quotas_catalog(),
            store=RuntimeStateStore(db_path=":memory:"),
            clock=lambda: now,
        )
        self.addCleanup(eng.store.close)
        return eng

    def test_proof1_warm_local_gpu_contiguous_time_blocks_early_eviction_and_warm_start(
        self,
    ) -> None:
        start = datetime(2026, 12, 31, 0, 0, 0, tzinfo=UTC)
        end = start + timedelta(hours=3)
        lanes = [
            _local_lane(0, "synth_local_a"),
            _local_lane(1, "synth_local_b"),
            _local_lane(2, "synth_local_c"),
        ]
        plan, session = _drain_plan(start, end, lanes)
        eng = self._mem_engine(start)
        clock_state = {"now": start}
        observed: list[tuple[datetime, str]] = []

        def runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
            observed.append((clock_state["now"], str(item["upstream_model"])))
            clock_state["now"] += timedelta(minutes=15)
            return {"succeeded": True, "status_code": 200, "trials_recorded": 1}

        metrics = execute_drain_waves(
            eng,
            plan,
            session,
            job_runner=runner,
            clock=lambda: clock_state["now"],
            warehouse_projector=lambda: {"rows_ingested": 12},
        )
        models_seq = [m for _ts, m in observed]
        self.assertEqual(metrics["jobs_completed"], 12)
        self.assertLessEqual(_count_switches(models_seq), 2)
        self.assertEqual(models_seq[:4], ["synth_local_a"] * 4)
        self.assertEqual(models_seq[4:8], ["synth_local_b"] * 4)
        self.assertEqual(models_seq[8:12], ["synth_local_c"] * 4)

        # Early infra-error eviction rotates immediately off synth_local_a and splits remainder.
        eng_err = self._mem_engine(start)
        err_clock = {"now": start}
        err_seq: list[str] = []

        def failing_a_runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
            model = str(item["upstream_model"])
            err_seq.append(model)
            err_clock["now"] += timedelta(minutes=15)
            if model == "synth_local_a":
                return {"succeeded": False, "status_code": 503, "trials_recorded": 0}
            return {"succeeded": True, "status_code": 200, "trials_recorded": 1}

        err_metrics = execute_drain_waves(
            eng_err,
            plan,
            session,
            job_runner=failing_a_runner,
            clock=lambda: err_clock["now"],
            warehouse_projector=lambda: {"rows_ingested": 9},
        )
        self.assertEqual(err_seq[:3], ["synth_local_a"] * 3)
        self.assertIn("local_gpu:synth_local_a", err_metrics["infra_halted_models"])
        post_a = err_seq[3:]
        self.assertGreaterEqual(len(post_a), 8)
        self.assertNotIn("synth_local_a", post_a)
        self.assertIn("synth_local_b", post_a)
        self.assertIn("synth_local_c", post_a)
        self.assertLessEqual(_count_switches(post_a), 1)

    def test_proof1b_warm_start_ordering_and_iteration_sliced_local_blocks(self) -> None:
        start = datetime(2026, 12, 31, 0, 0, 0, tzinfo=UTC)
        end = start + timedelta(hours=3)
        lanes = [
            _local_lane(0, "synth_local_a"),
            _local_lane(1, "synth_local_b"),
            _local_lane(2, "synth_local_c"),
        ]
        plan, session = _drain_plan(start, end, lanes)
        # Warm-start ordering puts an already-loaded model at block index 0 via hint or /api/ps.
        eng_warm = self._mem_engine(start)
        warm_clock = {"now": start}
        warm_seq: list[str] = []

        def warm_runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
            warm_seq.append(str(item["upstream_model"]))
            warm_clock["now"] += timedelta(minutes=15)
            return {"succeeded": True, "status_code": 200, "trials_recorded": 1}

        execute_drain_waves(
            eng_warm,
            plan,
            session,
            job_runner=warm_runner,
            clock=lambda: warm_clock["now"],
            warm_local_models=["synth_local_b"],
            warehouse_projector=lambda: {"rows_ingested": 12},
        )
        self.assertEqual(warm_seq[:4], ["synth_local_b"] * 4)
        self.assertLessEqual(_count_switches(warm_seq), 2)

        # Live /api/ps probe transport also places the resident model first.
        eng_ps = self._mem_engine(start)
        ps_seq: list[str] = []
        unbounded_plan, unbounded_session = _drain_plan(start, None, lanes)

        def ps_probe(_url: str, _hdrs: Mapping[str, str], _timeout: int) -> HttpTransportResponse:
            return HttpTransportResponse(
                status_code=200,
                body=json.dumps({"models": [{"name": "synth_local_c"}]}),
                headers={},
            )

        def ps_runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
            ps_seq.append(str(item["upstream_model"]))
            return {"succeeded": True, "status_code": 200, "trials_recorded": 1}

        execute_drain_waves(
            eng_ps,
            unbounded_plan,
            unbounded_session,
            job_runner=ps_runner,
            max_iterations=9,
            probe_transport=ps_probe,
            warehouse_projector=lambda: {"rows_ingested": 9},
        )
        self.assertEqual(ps_seq[:3], ["synth_local_c"] * 3)
        self.assertEqual(_count_switches(ps_seq), 2)

    def test_proof2_warehouse_passed_flag_rejects_gate_rejected_and_disagreement_and_self_heals(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            _write_minimal_graduation_workspace(ws)
            trace_file = ws / "eval_traces.jsonl"
            db_path = ws / "eval_warehouse.sqlite"
            records: list[dict[str, Any]] = []
            for idx in range(1, 4):
                records.append(
                    {
                        "episode_id": f"synth_gate_rej_ep_{idx}",
                        "trial_index": idx,
                        "timestamp_utc": f"2026-12-31T01:0{idx}:00Z",
                        "selected_model_id": "synth_cloud_base",
                        "provider": "cloudflare_workers_ai",
                        "upstream_model": "synth_gate_rej",
                        "status": "blocked",
                        "benchmark_passed": True,
                        "failure_ids": ["gate_rejected"],
                        "checker_evaluation": {"agreement_status": "blocked", "gate_passed": True},
                        "case_id": f"synth_case_{idx}",
                        "suite_id": "schema_compliance",
                        "split": "dev",
                        "latency_ms": 300,
                        "input_tokens": 80,
                        "output_tokens": 40,
                        "estimated_cost_usd": 0.0,
                    }
                )
                records.append(
                    {
                        "episode_id": f"synth_disagree_ep_{idx}",
                        "trial_index": idx,
                        "timestamp_utc": f"2026-12-31T01:1{idx}:00Z",
                        "selected_model_id": "synth_cloud_base",
                        "provider": "cloudflare_workers_ai",
                        "upstream_model": "synth_disagree",
                        "status": "reviewed",
                        "benchmark_passed": True,
                        "checker_evaluation": {
                            "agreement_status": "disagreement_flagged",
                            "gate_passed": True,
                        },
                        "case_id": f"synth_case_{idx}",
                        "suite_id": "schema_compliance",
                        "split": "dev",
                        "latency_ms": 310,
                        "input_tokens": 80,
                        "output_tokens": 40,
                        "estimated_cost_usd": 0.0,
                    }
                )
                records.append(
                    {
                        "episode_id": f"synth_clean_ep_{idx}",
                        "trial_index": idx,
                        "timestamp_utc": f"2026-12-31T01:2{idx}:00Z",
                        "selected_model_id": "synth_cloud_base",
                        "provider": "cloudflare_workers_ai",
                        "upstream_model": "synth_clean_pass",
                        "status": "reviewed",
                        "benchmark_passed": True,
                        "checker_evaluation": {"agreement_status": "agreed", "gate_passed": True},
                        "case_id": f"synth_case_{idx}",
                        "suite_id": "schema_compliance",
                        "split": "dev",
                        "latency_ms": 290,
                        "input_tokens": 80,
                        "output_tokens": 45,
                        "estimated_cost_usd": 0.0,
                    }
                )
            trace_file.write_text(
                "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
            )
            proj = project_eval_analytics(
                trajectory_input=trace_file, analytics_db=db_path, catalogs_dir=ws / "catalogs"
            )
            self.assertEqual(proj["rows_ingested"], 9)

            dossier = {r["upstream_model"]: r for r in read_warehouse_dossier_rows(db_path)}
            self.assertEqual(dossier["synth_gate_rej"]["pass_rate"], 0.0)
            self.assertEqual(dossier["synth_disagree"]["pass_rate"], 0.0)
            self.assertEqual(dossier["synth_clean_pass"]["pass_rate"], 1.0)

            cache_path = ws / "provider_models_cache.json"
            cf_key = "cloudflare_workers_ai|https://api.cloudflare.com/client/v4/accounts/a/ai/v1"
            cache_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "ttl_seconds": 86400,
                        "providers": {
                            cf_key: {
                                "provider": "cloudflare_workers_ai",
                                "reachable": True,
                                "discovered_models": [
                                    "synth_gate_rej",
                                    "synth_disagree",
                                    "synth_clean_pass",
                                ],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            onboard_rep = onboard_models_from_warehouse(
                workspace_root=ws,
                analytics_db_path=db_path,
                provider_models_cache_path=cache_path,
                apply=False,
            )
            self.assertEqual(
                [c["upstream_model"] for c in onboard_rep["candidates"]], ["synth_clean_pass"]
            )

            # Corrupt persisted rows to stale passed=1 and prove re-projection self-heals to 0.
            conn = sqlite3.connect(db_path)
            try:
                conn.execute("UPDATE fact_trials SET passed = 1")
                conn.commit()
            finally:
                conn.close()
            healed = project_eval_analytics(
                trajectory_input=trace_file, analytics_db=db_path, catalogs_dir=ws / "catalogs"
            )
            self.assertEqual(healed["rows_deduplicated"], 9)
            dossier_after = {r["upstream_model"]: r for r in read_warehouse_dossier_rows(db_path)}
            self.assertEqual(dossier_after["synth_gate_rej"]["pass_rate"], 0.0)
            self.assertEqual(dossier_after["synth_disagree"]["pass_rate"], 0.0)
            self.assertEqual(dossier_after["synth_clean_pass"]["pass_rate"], 1.0)

    def test_proof3_large_multi_model_batch_onboarding_overflows_cleanly_across_all_three_catalogs(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            shutil.copytree(Path("catalogs"), ws / "catalogs")
            db_path = ws / "eval_warehouse.sqlite"
            providers = ("groq", "nvidia_nim", "openrouter")
            dossier_rows = [
                (
                    f"synth_seed_slot_{i}",
                    providers[i % 3],
                    f"synth-org/synth-batch-model-{i:02d}-instruct",
                    f"synth-batch-model-{i:02d}",
                    8,
                    0.96,
                )
                for i in range(18)
            ]
            _seed_dossier_db(db_path, dossier_rows)
            cache_path = ws / "provider_models_cache.json"
            cache_providers: dict[str, Any] = {}
            for prov in providers:
                cache_providers[f"{prov}|https://{prov}.invalid/v1"] = {
                    "provider": prov,
                    "reachable": True,
                    "discovered_models": [r[2] for r in dossier_rows if r[1] == prov],
                }
            cache_path.write_text(
                json.dumps({"version": 1, "ttl_seconds": 86400, "providers": cache_providers}),
                encoding="utf-8",
            )
            report = onboard_models_from_warehouse(
                workspace_root=ws,
                analytics_db_path=db_path,
                provider_models_cache_path=cache_path,
                secret_backend="bitwarden",
                apply=True,
                open_pr=False,
            )
            self.assertEqual(report["status"], "applied", report["errors"])
            self.assertEqual(report["candidate_count"], 18)
            self.assertEqual(report["errors"], [])

            model_shards = [p.name for p in iter_catalog_source_files(ws / "catalogs/models.json")]
            cap_shards = [
                p.name for p in iter_catalog_source_files(ws / "catalogs/model_capabilities.json")
            ]
            prof_shards = [
                p.name for p in iter_catalog_source_files(ws / "catalogs/onboarding_profiles.json")
            ]
            self.assertTrue(any(n.startswith("06_graduated_cloud_slots") for n in model_shards))
            self.assertTrue(any(n.startswith("03_cloud_capabilities") for n in cap_shards))
            self.assertTrue(any(n.startswith("05_cloud_model_profiles") for n in prof_shards))

            self.assertEqual(catalog_line_cap_check(ws), [])
            self.assertEqual(validate_catalog_normalization(ws), [])
            hygiene = audit_catalog_hygiene(ws)
            self.assertEqual(hygiene["errors"], [])
            self.assertEqual(hygiene["oversized_catalogs"], [])

    def test_proof4_rubric_failure_taxonomy_and_url_safe_http_429_billing_guard(self) -> None:
        # (a) Graded trace with status="reviewed", agreement="agreed", benchmark_passed=False.
        rubric_trace = {
            "harness_id": "dev",
            "step_name": "eval_synth_rubric_case",
            "phase_before": "DRAFT_AND_CHECK",
            "phase_after": "REVIEWED",
            "status": "reviewed",
            "reward_signal": -0.5,
            "goal_complexity": "standard",
            "selected_model_id": "synth_rubric_slot",
            "timestamp_utc": "2026-12-31T02:00:00Z",
            "benchmark_passed": False,
            "checker_evaluation": {
                "drafter_model_id": "synth_rubric_slot",
                "checker_model_id": "synth_checker_slot",
                "agreement_status": "agreed",
                "gate_passed": True,
                "gate_hit_count": 0,
            },
        }
        row = trajectory_to_run_record(rubric_trace)
        self.assertEqual(row["failure_reason"], "rubric_failed")
        self.assertEqual(build_failure_taxonomy([row]), {"rubric_failed": 1})
        with tempfile.TemporaryDirectory() as tmp:
            trace_log = Path(tmp) / "synth_rubric.jsonl"
            trace_log.write_text(json.dumps(rubric_trace) + "\n", encoding="utf-8")
            digested = digest_trajectory_jsonl(trace_log)
            tax = digested["summary"]["failure_taxonomy"]
            self.assertEqual(tax.get("rubric_failed"), 1)
            self.assertNotIn("unclassified_failure", tax)

        # (b) HTTP 429 with billing-doc URLs classifies as rate_limit_exceeded, zero billing alerts.
        synth_body_429 = (
            "Quota exceeded for free tier; see https://ai.google.dev/gemini-api/docs/billing "
            "and /settings/billing"
        )
        self.assertFalse(is_billing_exhaustion_error(synth_body_429, status_code=429))
        self.assertEqual(
            classify_concrete_failure_reason(status_code=429, detail=synth_body_429),
            "rate_limit_exceeded",
        )
        job = {
            "pass_index": 1,
            "tested_role": "drafter",
            "slot_id": "synth_free_tier_slot",
            "display_slot_id": "synth_free_tier_slot",
            "checker_slot_id": "synth_checker",
            "case": {"case_id": "synth_case_429"},
        }
        report_429 = {
            "status": "error",
            "agreement_status": "blocked",
            "drafter": {
                "status": "error",
                "error": {
                    "status_code": 429,
                    "failure_id": "rate_limit_exceeded",
                    "detail": synth_body_429,
                },
            },
            "rl_trajectory_record": {"failure_ids": ["rate_limit_exceeded"], "reward_signal": -1.0},
        }
        metric_429 = extract_run_metric(job, report_429)
        self.assertEqual(metric_429["failure_reason"], "rate_limit_exceeded")
        self.assertFalse(metric_429["billing_required"])
        self.assertTrue(metric_429["rate_limited"])
        findings_429, is_bill_429 = fault_and_quarantine_findings(
            "synth_free_tier_slot",
            {"billing_required_hits": 0, "failure_reason": metric_429["failure_reason"]},
            reason=str(metric_429["failure_reason"]),
            fault_class="",
            last_err=synth_body_429,
        )
        self.assertFalse(is_bill_429)
        self.assertFalse(any("[BILLING_REQUIRED]" in f for f in findings_429))

        # Real HTTP 402 still classifies as billing_tier_unavailable and emits [BILLING_REQUIRED].
        self.assertEqual(
            classify_concrete_failure_reason(
                status_code=402, detail="Payment required: paid billing tier required"
            ),
            "billing_tier_unavailable",
        )
        findings_402, is_bill_402 = fault_and_quarantine_findings(
            "synth_paid_slot",
            {"billing_required_hits": 1, "failure_reason": "billing_tier_unavailable"},
            reason="billing_tier_unavailable",
            fault_class="",
            last_err="HTTP 402 (billing_tier_unavailable)",
        )
        self.assertTrue(is_bill_402)
        self.assertTrue(any("[BILLING_REQUIRED]" in f for f in findings_402))


if __name__ == "__main__":
    unittest.main()
