"""Unit tests for eval analytics warehouse projection."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters.analytics_parts.backend import apply_schema, connect_warehouse
from adapters.analytics_parts.paths import resolve_analytics_db_path
from adapters.analytics_parts.project import project_eval_analytics
from adapters.eval_sweep import main as eval_sweep_main

from mprovenAI.harness.catalog_hygiene import load_roadmap_slices
from mprovenAI.harness.runtime_policy import select_next_roadmap_slice


def _trace(**fields: Any) -> dict[str, Any]:
    payload = {
        "harness_id": "dev",
        "step_name": "synth-eval-step",
        "phase_before": "DRAFT",
        "phase_after": "DONE",
        "status": "committed",
        "reward_signal": 1.0,
        "goal_complexity": "standard",
        "selected_model_id": "synth-slot-a",
        "provider": "synth-provider-a",
        "upstream_model": "synth-upstream-a",
        "timestamp_utc": "2026-12-24T12:00:00Z",
        "latency_ms": 40,
        "ttft_ms": 10,
        "output_tokens": 12,
        "input_tokens": 8,
        "estimated_cost_usd": 0.02,
        "trial_index": 1,
        "passed": True,
        "skill_ids": ["synth-skill-lift"],
        "case_id": "synth-case-1",
        "suite_id": "synth-suite",
        "split": "dev",
        "tool_calls": [{"tool_id": "synth-tool", "call_index": 1, "latency_ms": 3}],
        "checker_evaluation": {
            "drafter_model_id": "synth-slot-a",
            "checker_model_id": "synth-slot-b",
            "agreement_status": "agreed",
            "gate_passed": True,
            "gate_hit_count": 0,
            "checker_latency_ms": 9,
        },
    }
    payload.update(fields)
    return payload


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


class TestEvalAnalyticsProjection(unittest.TestCase):
    """Verify idempotent ingestion, SCD2, views, redaction, and CLI wiring."""

    def test_idempotent_event_hash_reingestion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "synth-traces.jsonl"
            db_path = Path(tmp) / "synth-warehouse.sqlite"
            _write_jsonl(
                source, [_trace(), _trace(trial_index=2, timestamp_utc="2026-12-24T13:00:00Z")]
            )
            first = project_eval_analytics(
                trajectory_input=source, analytics_db=db_path, catalogs_dir=Path(tmp) / "catalogs"
            )
            second = project_eval_analytics(
                trajectory_input=source, analytics_db=db_path, catalogs_dir=Path(tmp) / "catalogs"
            )
            self.assertEqual(first["rows_ingested"], 2)
            self.assertEqual(second["rows_ingested"], 0)
            self.assertEqual(second["rows_deduplicated"], 2)
            self.assertEqual(second["table_counts"]["fact_trials"], 2)
            self.assertFalse(second["catalogs_mutated"])

    def test_scd2_model_version_transition(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "synth-traces.jsonl"
            db_path = Path(tmp) / "synth-warehouse.sqlite"
            _write_jsonl(
                source,
                [
                    _trace(quantization="synth-q4"),
                    _trace(
                        quantization="synth-q8",
                        timestamp_utc="2026-12-24T14:00:00Z",
                        trial_index=2,
                    ),
                ],
            )
            project_eval_analytics(trajectory_input=source, analytics_db=db_path)
            conn = sqlite3.connect(str(db_path))
            rows = conn.execute(
                "SELECT quantization, is_current FROM dim_models "
                "WHERE slot_id = ? AND upstream_model = ? ORDER BY model_sk",
                ("synth-slot-a", "synth-upstream-a"),
            ).fetchall()
            conn.close()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0], ("synth-q4", 0))
            self.assertEqual(rows[1], ("synth-q8", 1))

    def test_check_constraints_reject_invalid_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "synth-warehouse.sqlite"
            conn = connect_warehouse(db_path)
            apply_schema(conn)
            conn.execute(
                """
                INSERT INTO dim_models (
                  model_sk, slot_id, provider, upstream_model, provider_listing_hash,
                  quantization, context_window, effective_from_utc, effective_to_utc, is_current
                ) VALUES (1, 'synth-slot-a', 'synth-provider-a', 'synth-upstream-a', 'hash',
                          'unspecified', 0, '2026-12-24T12:00:00Z', NULL, 1)
                """
            )
            conn.execute(
                """
                INSERT INTO fact_runs (
                  run_sk, event_hash, run_id, started_at_utc, model_sk, case_sk, status
                )
                VALUES (1, 'synth-hash', 'synth-run', '2026-12-24T12:00:00Z', 1, NULL, 'committed')
                """
            )
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO fact_trials (
                      trial_sk, event_hash, run_sk, model_sk, case_sk, trial_index, ttft_ms,
                      total_latency_ms, output_tokens, cost_usd, verbosity_ratio, passed,
                      verdict_status, observed_at_utc, payload_sha256
                    ) VALUES (1, 'synth-bad', 1, 1, NULL, 1, 5, 4, 1, 0.0, 1.0, 1,
                              'agreed', '2026-12-24T12:00:00Z', 'synth-bad')
                    """
                )
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO fact_trials (
                      trial_sk, event_hash, run_sk, model_sk, case_sk, trial_index, ttft_ms,
                      total_latency_ms, output_tokens, cost_usd, verbosity_ratio, passed,
                      verdict_status, observed_at_utc, payload_sha256
                    ) VALUES (2, 'synth-cost', 1, 1, NULL, 1, 0, 4, 1, -1.0, 1.0, 1,
                              'agreed', '2026-12-24T12:00:00Z', 'synth-cost')
                    """
                )
            conn.close()

    def test_bridge_trial_skills_join_and_views(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "synth-traces.jsonl"
            db_path = Path(tmp) / "synth-warehouse.sqlite"
            _write_jsonl(
                source,
                [
                    _trace(),
                    _trace(
                        skill_ids=[],
                        passed=False,
                        status="blocked",
                        trial_index=2,
                        timestamp_utc="2026-12-24T12:30:00Z",
                        case_id="synth-case-1",
                    ),
                ],
            )
            project_eval_analytics(trajectory_input=source, analytics_db=db_path)
            conn = sqlite3.connect(str(db_path))
            joined = conn.execute(
                """
                SELECT b.skill_id, t.passed
                FROM bridge_trial_skills b
                JOIN fact_trials t ON t.trial_sk = b.trial_sk
                """
            ).fetchall()
            drift = conn.execute("SELECT slot_id, trial_count FROM v_model_daily_drift").fetchall()
            consistency = conn.execute(
                "SELECT case_id, is_consistent FROM v_pass_consistency"
            ).fetchall()
            lift = conn.execute(
                "SELECT skill_id, skill_lift_delta FROM v_skill_lift_pairs"
            ).fetchall()
            dossier = conn.execute(
                "SELECT slot_id, trial_count FROM v_model_behavior_dossier"
            ).fetchall()
            conn.close()
            self.assertEqual(joined, [("synth-skill-lift", 1)])
            self.assertTrue(drift)
            self.assertTrue(consistency)
            self.assertEqual(lift[0][0], "synth-skill-lift")
            self.assertTrue(dossier)

    def test_redaction_runs_ahead_of_warehouse_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "synth-traces.jsonl"
            db_path = Path(tmp) / "synth-warehouse.sqlite"
            secret = "sk-" + ("a" * 32)
            _write_jsonl(source, [_trace(notes=f"token {secret}")])
            project_eval_analytics(trajectory_input=source, analytics_db=db_path)
            conn = sqlite3.connect(str(db_path))
            payload = conn.execute("SELECT payload_text FROM dim_payloads").fetchone()[0]
            conn.close()
            self.assertNotIn(secret, payload)
            self.assertIn("[REDACTED]", payload)

    def test_catalogs_write_guard_rejects_protected_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            catalogs = Path(tmp) / "catalogs"
            catalogs.mkdir()
            with self.assertRaises(ValueError):
                resolve_analytics_db_path(catalogs / "warehouse.sqlite", catalogs_dir=catalogs)

    def test_offline_cli_project_analytics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "synth-traces.jsonl"
            db_path = Path(tmp) / "synth-warehouse.sqlite"
            _write_jsonl(source, [_trace()])
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = eval_sweep_main(
                    [
                        "--project-analytics",
                        "--trajectory-input",
                        str(source),
                        "--analytics-db",
                        str(db_path),
                    ]
                )
            self.assertEqual(rc, 0)
            text = buf.getvalue()
            self.assertIn("Rows ingested: 1", text)
            self.assertIn("Catalogs mutated: False", text)
            json_buf = io.StringIO()
            with redirect_stdout(json_buf):
                rc_json = eval_sweep_main(
                    [
                        "--project-analytics",
                        "--trajectory-input",
                        str(source),
                        "--analytics-db",
                        str(db_path),
                        "--json",
                    ]
                )
            self.assertEqual(rc_json, 0)
            report = json.loads(json_buf.getvalue())
            self.assertEqual(report["rows_deduplicated"], 1)
            self.assertFalse(report["catalogs_mutated"])

    def test_env_override_isolates_warehouse_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "synth-env.sqlite"
            with patch.dict(os.environ, {"MPROVEN_ANALYTICS_DB_PATH": str(db_path)}, clear=False):
                resolved = resolve_analytics_db_path()
            self.assertEqual(resolved, db_path.resolve())

    def test_roadmap_archives_slice_and_ranks_reward_loop(self) -> None:
        active, completed, errs = load_roadmap_slices(Path("."))
        self.assertEqual(errs, [])
        active_ids = {item["slice_id"] for item in active}
        completed_by_id = {item["slice_id"]: item for item in completed}
        self.assertNotIn("eval-analytics-db-projection", active_ids)
        archived = completed_by_id["eval-analytics-db-projection"]
        self.assertEqual(archived["pr_ref"], "#143")
        self.assertEqual(archived["status"], "completed")
        self.assertEqual(
            completed_by_id["eval-verifier-bias-and-silent-drift-guards"]["merged_commit"],
            "720e78fa33df7451a85e10318146f25708b745cc",
        )
        selected = select_next_roadmap_slice(Path("."))["selected_slice"]
        self.assertIsInstance(selected, dict)
        assert isinstance(selected, dict)
        self.assertIn(selected["slice_id"], active_ids)


if __name__ == "__main__":
    unittest.main()
