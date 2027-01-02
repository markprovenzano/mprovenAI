"""Anti-mock proofs for variant slugs, failure taxonomy, digest filters, and policy gate."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.analytics_parts.project import project_eval_analytics
from adapters.eval_parts.cli import main as eval_sweep_main
from adapters.eval_parts.execution.job_guards import enrich_trajectory_for_case
from adapters.eval_parts.faults.failure_reasons import (
    classify_concrete_failure_reason,
    specific_part_reason,
)
from adapters.eval_parts.scoring.digest import (
    digest_trajectory_jsonl,
    format_actionable_scoreboard,
)
from adapters.eval_parts.scoring.metrics import (
    extract_run_metric,
    is_billing_required_report,
    trajectory_to_run_record,
)
from adapters.eval_parts.scoring.taxonomy import build_failure_taxonomy
from adapters.onboarding_parts.local_roster_hygiene import load_local_roster_hygiene_policy
from adapters.onboarding_parts.model_onboard_warehouse import read_warehouse_dossier_rows

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_check_rules.policy_cap_gate import uncataloged_policy_cap_check
from mprovenAI.harness.validate import load_schema, validate_payload


def _variant_trace(  # noqa: PLR0913
    slot_id: str,
    upstream_model: str | None,
    *,
    idx: int,
    status: str = "reviewed",
    agreement: str = "agreed",
    benchmark_passed: bool | None = True,
    failure_ids: list[str] | None = None,
    timestamp_utc: str = "2026-12-31T01:00:00Z",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "harness_id": "dev",
        "step_name": f"eval_variant_synth_case_{idx}",
        "phase_before": "DRAFT_AND_CHECK",
        "phase_after": "REVIEWED" if status == "reviewed" else None,
        "status": status,
        "reward_signal": 1.0 if status == "reviewed" else -1.0,
        "goal_complexity": "standard",
        "selected_model_id": slot_id,
        "timestamp_utc": timestamp_utc,
        "latency_ms": 210,
        "input_tokens": 90,
        "output_tokens": 45,
        "checker_evaluation": {
            "drafter_model_id": slot_id,
            "checker_model_id": "synth_checker_slot",
            "agreement_status": agreement,
            "gate_passed": status == "reviewed",
            "gate_hit_count": 0 if status == "reviewed" else 1,
        },
    }
    if upstream_model is not None:
        record["version_provenance"] = {
            "prompt_template_hash": "synth_hash_1",
            "model_slot_id": slot_id,
            "upstream_model": upstream_model,
            "dataset_revision": "synth_rev_1",
        }
    if benchmark_passed is not None:
        record["benchmark_passed"] = benchmark_passed
    if failure_ids is not None:
        record["failure_ids"] = list(failure_ids)
    if extra:
        record.update(extra)
    return record


def _live_failed_job_and_report(
    slot_id: str,
    case_id: str,
    *,
    status_code: int,
    detail: str,
    raw_failure_id: str = "model_unavailable",
) -> tuple[dict[str, Any], dict[str, Any]]:
    job = {
        "pass_index": 1,
        "tested_role": "drafter",
        "slot_id": slot_id,
        "display_slot_id": slot_id,
        "checker_slot_id": "synth_checker",
        "case": {"case_id": case_id},
    }
    report = {
        "status": "error",
        "agreement_status": "blocked",
        "drafter": {
            "status": "error",
            "error": {
                "status_code": status_code,
                "failure_id": raw_failure_id,
                "detail": detail,
            },
        },
        "rl_trajectory_record": {
            "harness_id": "dev",
            "step_name": f"eval_{case_id}",
            "phase_before": "DRAFT_AND_CHECK",
            "phase_after": None,
            "status": "blocked",
            "reward_signal": -1.0,
            "goal_complexity": "standard",
            "selected_model_id": slot_id,
            "timestamp_utc": "2026-12-31T01:30:00Z",
            "failure_ids": [raw_failure_id],
            "checker_evaluation": {
                "drafter_model_id": slot_id,
                "checker_model_id": "synth_checker",
                "agreement_status": "blocked",
                "gate_passed": False,
                "gate_hit_count": 1,
            },
        },
    }
    return job, report


class TestEvalVariantSlugsFailureTaxonomyAndHygieneGate(unittest.TestCase):
    """End-to-end anti-mock proofs for Issues #223 and #225 using synthetic synth_* fixtures."""

    def test_proof1_variant_slug_isolation_and_zero_quarantine_bleed(self) -> None:
        traces = [
            *(
                _variant_trace("synth_slot_base", "synth_var_healthy", idx=i, benchmark_passed=True)
                for i in range(1, 4)
            ),
            *(
                _variant_trace(
                    "synth_slot_base",
                    "synth_var_broken",
                    idx=i,
                    status="blocked",
                    agreement="blocked",
                    benchmark_passed=None,
                    failure_ids=["internal_param_error"],
                )
                for i in range(1, 4)
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "synth_variant_traces.jsonl"
            log_path.write_text("\n".join(json.dumps(t) for t in traces) + "\n", encoding="utf-8")
            report = digest_trajectory_jsonl(log_path, include_variants=True)
            by_slot = report["summary"]["by_slot"]
            feedback = report["routing_feedback"]
            outcomes = feedback["slot_outcomes"]

            healthy_key = "synth_slot_base[synth_var_healthy]"
            broken_key = "synth_slot_base[synth_var_broken]"
            self.assertIn(healthy_key, by_slot)
            self.assertIn(broken_key, by_slot)
            self.assertNotIn("synth_slot_base[eval_variant]", by_slot)
            self.assertNotIn("synth_slot_base[eval_variant]", outcomes)

            self.assertEqual(by_slot[healthy_key]["pass_rate"], 1.0)
            self.assertEqual(by_slot[healthy_key]["runs"], 3)
            self.assertFalse(outcomes[healthy_key]["quarantined"])
            self.assertEqual(outcomes[healthy_key]["health_status"], "healthy")
            self.assertNotIn(healthy_key, feedback["quarantined_slots"])

            self.assertTrue(outcomes[broken_key]["quarantined"])
            self.assertEqual(outcomes[broken_key]["quarantine_reason"], "internal_param_error")
            self.assertIn(broken_key, feedback["quarantined_slots"])

            card = format_actionable_scoreboard(report)
            self.assertIn(healthy_key, card)
            self.assertIn(broken_key, card)
            self.assertNotIn("synth_slot_base[eval_variant]", card)

        # Historical trace lacking upstream_model falls back; screen_passed copies symmetrically.
        legacy_row = trajectory_to_run_record(
            _variant_trace(
                "synth_slot_base", None, idx=9, status="reviewed", extra={"screen_passed": False}
            )
        )
        self.assertEqual(legacy_row["slot_id"], "synth_slot_base[eval_variant]")
        self.assertIs(legacy_row["screen_passed"], False)

    def test_proof2_granular_failure_taxonomy_splits_vague_model_unavailable(self) -> None:
        cases: list[tuple[str, dict[str, Any], str]] = [
            (
                "synth_slot_refused",
                {
                    "failure_ids": ["model_unavailable"],
                    "last_error_reason": "[WinError 10061] ConnectionRefusedError: ECONNREFUSED",
                },
                "connection_refused",
            ),
            (
                "synth_slot_timeout",
                {
                    "failure_ids": ["model_unavailable"],
                    "last_error_reason": "socket read timed out after 30s",
                },
                "request_timeout",
            ),
            (
                "synth_slot_503",
                {
                    "failure_ids": ["model_unavailable"],
                    "last_http_status": 503,
                    "last_error_reason": "HTTP 503: upstream service overloaded",
                },
                "upstream_503_overloaded",
            ),
            (
                "synth_slot_404",
                {
                    "failure_ids": ["model_unavailable"],
                    "last_http_status": 404,
                    "last_error_reason": "HTTP 404: synth_missing_model not found",
                },
                "http_404_not_found",
            ),
            (
                "synth_slot_401",
                {
                    "failure_ids": ["model_unavailable"],
                    "last_http_status": 401,
                    "last_error_reason": "HTTP 401: invalid api key",
                },
                "auth_error",
            ),
            (
                "synth_slot_403",
                {
                    "failure_ids": ["model_unavailable"],
                    "last_http_status": 403,
                    "last_error_reason": "HTTP 403: forbidden credential",
                },
                "auth_error",
            ),
            (
                "synth_slot_402",
                {
                    "failure_ids": ["model_unavailable"],
                    "last_http_status": 402,
                    "last_error_reason": "HTTP 402: billing tier required",
                },
                "billing_tier_unavailable",
            ),
            (
                "synth_slot_400",
                {
                    "failure_ids": ["model_unavailable"],
                    "last_http_status": 400,
                    "last_error_reason": "HTTP 400: bad request schema",
                },
                "http_400_bad_request",
            ),
        ]
        normalized_runs: list[dict[str, Any]] = []
        for idx, (slot_id, err_fields, expected) in enumerate(cases, start=1):
            trace = {
                "harness_id": "dev",
                "step_name": f"eval_case_{idx}",
                "status": "blocked",
                "selected_model_id": slot_id,
                "reward_signal": -1.0,
                **err_fields,
            }
            row = trajectory_to_run_record(trace)
            self.assertEqual(row["failure_reason"], expected)
            self.assertTrue(row["infra_fault"])
            normalized_runs.append(row)

        taxonomy = build_failure_taxonomy(normalized_runs)
        self.assertNotIn("model_unavailable", taxonomy)
        self.assertEqual(taxonomy["connection_refused"], 1)
        self.assertEqual(taxonomy["request_timeout"], 1)
        self.assertEqual(taxonomy["upstream_503_overloaded"], 1)
        self.assertEqual(taxonomy["http_404_not_found"], 1)
        self.assertEqual(taxonomy["auth_error"], 2)
        self.assertEqual(taxonomy["billing_tier_unavailable"], 1)
        self.assertEqual(taxonomy["http_400_bad_request"], 1)

        # Unattributed error lacking status code and detail still falls back cleanly.
        unattributed = trajectory_to_run_record(
            {
                "harness_id": "dev",
                "step_name": "eval_case_unattributed",
                "status": "blocked",
                "selected_model_id": "synth_slot_unknown",
                "failure_ids": ["model_unavailable"],
                "reward_signal": -1.0,
            }
        )
        self.assertEqual(unattributed["failure_reason"], "model_unavailable")
        self.assertTrue(unattributed["infra_fault"])
        self.assertEqual(
            classify_concrete_failure_reason(failure_id="model_unavailable"),
            "model_unavailable",
        )

        # End-to-end persistence round-trip: live failed reports -> extract_run_metric ->
        # enrich_trajectory_for_case -> schema validation -> JSONL -> digest_trajectory_jsonl.
        traj_schema = load_schema(Path("catalogs/schemas/rl_trajectory_record.json"))
        live_specs = (
            (
                "synth_live_503",
                "synth_c503",
                503,
                "upstream service overloaded",
                "upstream_503_overloaded",
            ),
            ("synth_live_401", "synth_c401", 401, "Unauthorized", "auth_error"),
        )
        persisted_traces: list[dict[str, Any]] = []
        for slot_id, case_id, code, detail, expected in live_specs:
            job, report = _live_failed_job_and_report(
                slot_id, case_id, status_code=code, detail=detail
            )
            metric = extract_run_metric(job, report)
            self.assertEqual(metric["failure_reason"], expected)
            self.assertTrue(metric["infra_fault"])
            enriched = enrich_trajectory_for_case(
                report["rl_trajectory_record"], job["case"], metric
            )
            self.assertEqual(enriched["failure_ids"], [expected])
            self.assertEqual(validate_payload(enriched, traj_schema), [])
            persisted_traces.append(enriched)

        with tempfile.TemporaryDirectory() as tmp:
            rt_path = Path(tmp) / "live_roundtrip_traces.jsonl"
            rt_path.write_text(
                "\n".join(json.dumps(t) for t in persisted_traces) + "\n", encoding="utf-8"
            )
            digested = digest_trajectory_jsonl(rt_path)
            self.assertEqual(
                digested["summary"]["by_slot"]["synth_live_503"]["failure_reason"],
                "upstream_503_overloaded",
            )
            self.assertEqual(
                digested["summary"]["by_slot"]["synth_live_401"]["failure_reason"],
                "auth_error",
            )
            rt_taxonomy = digested["summary"]["failure_taxonomy"]
            self.assertEqual(rt_taxonomy["upstream_503_overloaded"], 1)
            self.assertEqual(rt_taxonomy["auth_error"], 1)
            self.assertNotIn("model_unavailable", rt_taxonomy)

        # (a) Generic Cloudflare detail without 401/403/1010 must not classify as auth_error.
        cf_generic = classify_concrete_failure_reason(
            failure_id="model_unavailable",
            detail="cloudflare workers ai internal failure",
        )
        self.assertNotEqual(cf_generic, "auth_error")
        self.assertEqual(cf_generic, "model_unavailable")
        self.assertEqual(
            classify_concrete_failure_reason(detail="Cloudflare Error 1010 access denied"),
            "auth_error",
        )
        # (b) Unattributed error part without unreachable signal returns model_unavailable.
        self.assertEqual(specific_part_reason({"status": "error"}), "model_unavailable")
        self.assertEqual(
            specific_part_reason({"status": "error", "error": {}}), "model_unavailable"
        )

    def test_proof2_checker_infra_faults_and_billing_tier_sync(self) -> None:
        checker_faults = (
            "connection_refused",
            "request_timeout",
            "upstream_503_overloaded",
            "auth_error",
            "billing_tier_unavailable",
        )
        for fid in checker_faults:
            job = {
                "pass_index": 1,
                "tested_role": "drafter",
                "slot_id": "synth_drafter_ok",
                "display_slot_id": "synth_drafter_ok",
                "checker_slot_id": "synth_checker_bad",
                "case": {"case_id": f"synth_chk_{fid}"},
            }
            report = {
                "status": "error",
                "agreement_status": "blocked",
                "drafter": {"status": "ok", "output_text": "valid"},
                "mismatch_checker": {"status": "error", "error": {"failure_id": fid}},
                "gates": {"passed": True},
                "rl_trajectory_record": {"reward_signal": -1.0},
            }
            metric = extract_run_metric(job, report)
            self.assertTrue(metric["checker_infra"], msg=f"expected checker_infra for {fid}")
            self.assertEqual(metric["fault_owner"], "checker", msg=f"wrong owner for {fid}")
            self.assertIsNone(metric["reward_signal"])

        for billing_id in ("billing_required", "billing_tier_unavailable"):
            self.assertTrue(
                is_billing_required_report({"rl_trajectory_record": {"failure_ids": [billing_id]}})
            )
        self.assertFalse(
            is_billing_required_report({"rl_trajectory_record": {"failure_ids": ["auth_error"]}})
        )

    def test_proof3_digest_only_since_and_active_only_filters(self) -> None:
        now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)
        old_ts = (now - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        recent_ts = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cat_dir = root / "catalogs"
            cat_dir.mkdir(parents=True)
            (cat_dir / "models.json").write_text(
                json.dumps(
                    {
                        "models": [
                            {"model_id": "synth_active_canonical_slot", "status": "active"},
                            {"model_id": "synth_paused_slot", "status": "paused"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            traces = [
                # Old trace on legacy/retired slot (10 days old) + old 429 rate-limit noise.
                {
                    "harness_id": "dev",
                    "step_name": "eval_case_old_legacy",
                    "status": "blocked",
                    "selected_model_id": "synth_legacy_retired_slot",
                    "failure_ids": ["rate_limit_exceeded"],
                    "timestamp_utc": old_ts,
                    "reward_signal": -1.0,
                },
                # Recent trace on legacy/retired slot (excluded by --active-only).
                {
                    "harness_id": "dev",
                    "step_name": "eval_case_recent_legacy",
                    "status": "reviewed",
                    "selected_model_id": "synth_legacy_retired_slot",
                    "timestamp_utc": recent_ts,
                    "reward_signal": 1.0,
                },
                # Old rate-limit noise on active slot (excluded by --since 24h).
                {
                    "harness_id": "dev",
                    "step_name": "eval_case_old_rl",
                    "status": "blocked",
                    "selected_model_id": "synth_active_canonical_slot",
                    "failure_ids": ["rate_limit_exceeded"],
                    "timestamp_utc": old_ts,
                    "reward_signal": -1.0,
                },
                # Recent passing trace on active canonical slot (kept).
                {
                    "harness_id": "dev",
                    "step_name": "eval_case_recent_ok",
                    "status": "reviewed",
                    "selected_model_id": "synth_active_canonical_slot",
                    "benchmark_passed": True,
                    "timestamp_utc": recent_ts,
                    "reward_signal": 1.0,
                },
                # Recent variant trace on active canonical slot (kept with --include-variants).
                _variant_trace(
                    "synth_active_canonical_slot",
                    "synth_var_recent",
                    idx=1,
                    timestamp_utc=recent_ts,
                ),
            ]
            log_path = root / "traces.jsonl"
            log_path.write_text("\n".join(json.dumps(t) for t in traces) + "\n", encoding="utf-8")
            before_sha = hashlib.sha256(log_path.read_bytes()).hexdigest()

            # Direct digest builder with --since 24h + --active-only + --include-variants.
            filtered = digest_trajectory_jsonl(
                log_path,
                include_variants=True,
                since="24h",
                active_only=True,
                catalogs_dir=cat_dir,
                now_utc=now,
            )
            by_slot = filtered["summary"]["by_slot"]
            self.assertEqual(
                sorted(by_slot),
                [
                    "synth_active_canonical_slot",
                    "synth_active_canonical_slot[synth_var_recent]",
                ],
            )
            self.assertEqual(filtered["excluded_since_runs"], 2)
            self.assertEqual(filtered["excluded_inactive_runs"], 1)
            self.assertEqual(
                filtered["summary"]["by_slot"]["synth_active_canonical_slot"]["rate_limit_hits"], 0
            )
            self.assertEqual(filtered["filters"]["since"], "24h")
            self.assertTrue(filtered["filters"]["active_only"])

            card = format_actionable_scoreboard(filtered)
            self.assertIn("Digest filters:", card)
            self.assertIn("since=24h", card)
            self.assertIn("active_only=True", card)

            # ISO-8601 UTC cutoff via real CLI entrypoint.
            iso_cutoff = (now - timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = eval_sweep_main(
                    [
                        "--digest-only",
                        str(log_path),
                        "--since",
                        iso_cutoff,
                        "--active-only",
                        "--json",
                    ],
                    catalogs_dir=cat_dir,
                )
            self.assertEqual(rc, 0)
            cli_report = json.loads(buf.getvalue())
            self.assertEqual(
                sorted(cli_report["summary"]["by_slot"]), ["synth_active_canonical_slot"]
            )
            self.assertEqual(cli_report["filters"]["since_utc"], iso_cutoff)

            # Default behavior without filters stays backward-compatible.
            unfiltered = digest_trajectory_jsonl(log_path)
            self.assertNotIn("filters", unfiltered)
            self.assertEqual(unfiltered["total_runs"], 4)
            self.assertEqual(hashlib.sha256(log_path.read_bytes()).hexdigest(), before_sha)

    def test_proof4_warehouse_reprojection_self_heal_and_screen_passed_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            cat_dir = ws / "catalogs"
            cat_dir.mkdir(parents=True)
            (cat_dir / "models.json").write_text(json.dumps({"models": []}), encoding="utf-8")
            (cat_dir / "models_retired.json").write_text(
                json.dumps({"retired_models": []}), encoding="utf-8"
            )
            (cat_dir / "telemetry.json").write_text(json.dumps({"telemetry": []}), encoding="utf-8")

            records = [
                {
                    "episode_id": "synth_ep_bench_fail",
                    "trial_index": 1,
                    "timestamp_utc": "2026-12-31T01:01:00Z",
                    "selected_model_id": "synth_wh_slot",
                    "provider": "synth_prov",
                    "upstream_model": "synth_wh_bench_fail",
                    "status": "ok",
                    "benchmark_passed": False,
                    "case_id": "synth_case_bench",
                    "suite_id": "schema_compliance",
                    "split": "dev",
                    "latency_ms": 300,
                    "input_tokens": 80,
                    "output_tokens": 40,
                },
                {
                    "episode_id": "synth_ep_screen_fail",
                    "trial_index": 1,
                    "timestamp_utc": "2026-12-31T01:02:00Z",
                    "selected_model_id": "synth_wh_slot",
                    "provider": "synth_prov",
                    "upstream_model": "synth_wh_screen_fail",
                    "status": "ok",
                    "screen_passed": False,
                    "case_id": "synth_case_screen",
                    "suite_id": "schema_compliance",
                    "split": "dev",
                    "latency_ms": 280,
                    "input_tokens": 75,
                    "output_tokens": 35,
                },
            ]
            trace_file = ws / "synth_wh_traces.jsonl"
            trace_file.write_text(
                "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
            )
            db_path = ws / "eval_warehouse.sqlite"

            first = project_eval_analytics(
                trajectory_input=trace_file, analytics_db=db_path, catalogs_dir=cat_dir
            )
            self.assertEqual(first["rows_ingested"], 2)

            # Corrupt one fact_trials.passed cell to stale 1 for the benchmark_passed=False trace.
            conn = sqlite3.connect(db_path)
            try:
                conn.execute(
                    """
                    UPDATE fact_trials
                    SET passed = 1
                    WHERE model_sk IN (
                        SELECT model_sk FROM dim_models WHERE upstream_model = 'synth_wh_bench_fail'
                    )
                    """
                )
                conn.commit()
                stale_val = conn.execute(
                    """
                    SELECT ft.passed
                    FROM fact_trials ft
                    JOIN dim_models dm ON dm.model_sk = ft.model_sk
                    WHERE dm.upstream_model = 'synth_wh_bench_fail'
                    """
                ).fetchone()[0]
                self.assertEqual(stale_val, 1)
            finally:
                conn.close()

            # Re-project and verify idempotent self-heal back to passed=0 and 0.0% pass_rate.
            second = project_eval_analytics(
                trajectory_input=trace_file, analytics_db=db_path, catalogs_dir=cat_dir
            )
            self.assertEqual(second["rows_deduplicated"], 2)
            self.assertEqual(second["rows_ingested"], 0)

            conn = sqlite3.connect(db_path)
            try:
                healed_val = conn.execute(
                    """
                    SELECT ft.passed
                    FROM fact_trials ft
                    JOIN dim_models dm ON dm.model_sk = ft.model_sk
                    WHERE dm.upstream_model = 'synth_wh_bench_fail'
                    """
                ).fetchone()[0]
                self.assertEqual(healed_val, 0)
            finally:
                conn.close()

            dossier = {r["upstream_model"]: r for r in read_warehouse_dossier_rows(db_path)}
            self.assertEqual(dossier["synth_wh_bench_fail"]["pass_rate"], 0.0)
            self.assertEqual(dossier["synth_wh_screen_fail"]["pass_rate"], 0.0)

    def test_proof5_broadened_policy_cap_gate_and_catalog_only_local_roster_hygiene(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            eval_dir = root / "adapters" / "eval_parts"
            onboard_dir = root / "adapters" / "onboarding_parts"
            eval_dir.mkdir(parents=True)
            onboard_dir.mkdir(parents=True)

            bad_onboard = onboard_dir / "synth_hygiene_bad.py"
            bad_onboard.write_text(
                "\n".join(
                    [
                        "class SynthPolicy:",
                        "    weak_pass_rate_ceiling: float = 0.65",
                        "def read_floor(policy: dict) -> float:",
                        '    return float(policy.get("high_pass_keep_floor", default=0.85))',
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            bad_eval = eval_dir / "synth_eval_bad.py"
            bad_eval.write_text(
                "def plan() -> int:\n    base_concurrency: int = 4\n    return base_concurrency\n",
                encoding="utf-8",
            )
            hits = uncataloged_policy_cap_check([bad_onboard, bad_eval], base_dir=root)
            joined = "\n".join(hits)
            self.assertIn("weak_pass_rate_ceiling", joined)
            self.assertIn("high_pass_keep_floor", joined)
            self.assertIn("base_concurrency", joined)
            self.assertEqual(len(hits), 3)

        # Real repo local_roster_hygiene.py passes cleanly and loads all 5 fields from catalog.
        repo_root = Path(".").resolve()
        real_hygiene = repo_root / "adapters" / "onboarding_parts" / "local_roster_hygiene.py"
        self.assertEqual(uncataloged_policy_cap_check([real_hygiene], base_dir=repo_root), [])

        loaded_cat, err = load_catalog_payload(repo_root / "catalogs" / "eval_benchmarks.json")
        self.assertIsNone(err)
        assert isinstance(loaded_cat, dict)
        expected = loaded_cat["local_roster_hygiene_policy"]
        policy = load_local_roster_hygiene_policy()
        self.assertEqual(policy.min_samples_for_advisory, expected["min_samples_for_advisory"])
        self.assertEqual(policy.high_pass_keep_floor, expected["high_pass_keep_floor"])
        self.assertEqual(policy.weak_pass_rate_ceiling, expected["weak_pass_rate_ceiling"])
        self.assertEqual(policy.slow_warm_p50_ms_ceiling, expected["slow_warm_p50_ms_ceiling"])
        self.assertEqual(policy.keep_top_n_fast_reliable, expected["keep_top_n_fast_reliable"])


if __name__ == "__main__":
    unittest.main()
