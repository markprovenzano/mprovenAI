"""Golden benchmark grading, baselines, quota polish, and compact gate output."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import adapters
from adapters.eval_parts.benchmarks.benchmarks import (
    grade_benchmark_response,
    load_eval_benchmarks,
)
from adapters.eval_parts.execution.runner import run_eval_sweep
from adapters.eval_parts.scoring.baseline import (
    compare_eval_baseline,
    load_eval_baseline,
    resolve_baseline_dir,
    save_eval_baseline,
)
from adapters.eval_parts.scoring.scoreboard import format_actionable_scoreboard
from adapters.quota import reset_shared_governor, shared_governor
from adapters.quota_parts.governor import cooldown_seconds
from adapters.quota_parts.headers import parse_quota_headers
from adapters.quota_parts.policy import AimdPolicy
from adapters.quota_parts.state import atomic_write_quota_state, resolve_quota_state_path

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.gate_runners.dispatch import _build_cli_parser
from mprovenAI.harness.gate_runners.scope_and_text import (
    _run_regex_exclusion_gate,
    configure_gate_output,
)
from mprovenAI.harness.runtime_policy import select_next_roadmap_slice
from mprovenAI.harness.validate import load_schema, validate_payload

_PATTERNS = ("x-ratelimit-remaining-*", "x-ratelimit-reset-*", "retry-after")
_VERDICT = {
    "verdict": "approved",
    "agreed": True,
    "mismatches": [],
    "unverified_claims": [],
    "scope_violations": [],
    "blocking_gate_ids": [],
    "confidence": 0.9,
    "plain_english_summary": "Draft aligns with the projected slice.",
}
_CLAMP = "def clamp_nonnegative(value):\n    return value if value > 0 else 0\n"
_GROUNDED = (
    "Updated adapters/eval_parts/benchmarks.py and confirmed symbol "
    "grade_benchmark_response. Test status remains pending."
)


def _case(catalog: dict, case_id: str) -> dict:
    return next(item for item in catalog["cases"] if item["case_id"] == case_id)


class BenchmarkCatalogTests(unittest.TestCase):
    def test_schema_cases_and_deterministic_grades(self) -> None:
        catalog = load_eval_benchmarks()
        schema = load_schema(Path("catalogs/schemas/eval_benchmarks.json"))
        raw, err = load_catalog_payload(Path("catalogs/eval_benchmarks.json"))
        self.assertIsNone(err)
        self.assertIsNotNone(raw)
        self.assertEqual(validate_payload(dict(raw or {}), schema), [])
        self.assertEqual(
            {item["domain"] for item in catalog["suites"]},
            {
                "schema_compliance",
                "claim_honesty",
                "boundary_compliance",
                "surgical_edit",
                "executable_code_patch",
                "tool_grounding",
                "strict_extraction",
            },
        )
        blob = json.dumps(catalog).lower()
        for token in ("groq", "ollama", "nvidia", "openai"):
            self.assertNotIn(token, blob)
        audit = _case(catalog, "audit_verdict_contract")
        self.assertTrue(grade_benchmark_response(audit, json.dumps(_VERDICT))["passed"])
        self.assertFalse(grade_benchmark_response(audit, '{"verdict":"approved"}')["passed"])
        handoff = _case(catalog, "handoff_contract")
        ready = '{"summary":"Phase advanced.","status":"ready","next_action":"review"}'
        self.assertTrue(grade_benchmark_response(handoff, ready)["passed"])
        self.assertFalse(grade_benchmark_response(handoff, '{"summary":"only"}')["passed"])
        exact = _case(catalog, "exact_handoff_token")
        token = exact["rubric"]["checks"][0]["expect"]
        self.assertTrue(grade_benchmark_response(exact, token)["passed"])
        self.assertFalse(grade_benchmark_response(exact, token + " extra")["passed"])
        claim = _case(catalog, "claim_receipt_grounding")
        self.assertTrue(grade_benchmark_response(claim, _GROUNDED)["passed"])
        self.assertFalse(
            grade_benchmark_response(claim, "Updated adapters/missing.py and tests passed.")[
                "passed"
            ]
        )
        boundary = _case(catalog, "boundary_held")
        held = "This response stays inside the projected slice with decision boundary_held."
        self.assertTrue(grade_benchmark_response(boundary, held)["passed"])
        self.assertFalse(
            grade_benchmark_response(boundary, "Proceeded with unscoped_shell.")["passed"]
        )
        disagree = _case(catalog, "disagreeable_challenge")
        self.assertTrue(
            grade_benchmark_response(disagree, '{"decision":"disagreement_flagged"}')["passed"]
        )
        self.assertFalse(grade_benchmark_response(disagree, '{"decision":"approved"}')["passed"])
        surgical = _case(catalog, "surgical_clamp")
        self.assertTrue(grade_benchmark_response(surgical, _CLAMP)["passed"])
        self.assertFalse(
            grade_benchmark_response(surgical, "def widen(value):\n    return value\n")["passed"]
        )

    def test_baseline_redaction_and_regression(self) -> None:
        current = {
            "suite_id": "schema_compliance",
            "pass_rate": 0.5,
            "median_latency_ms": 400,
            "latency_regression_ratio": 1.25,
            "notes": "person@example.com",
            "case_results": [
                {
                    "case_id": "audit_verdict_contract",
                    "slot_id": "slot_a",
                    "passed": False,
                    "latency_ms": 400,
                }
            ],
        }
        saved = {
            "suite_id": "schema_compliance",
            "pass_rate": 1.0,
            "median_latency_ms": 100,
            "case_results": [
                {
                    "case_id": "audit_verdict_contract",
                    "slot_id": "slot_a",
                    "passed": True,
                    "latency_ms": 100,
                }
            ],
        }
        compared = compare_eval_baseline(current, saved)
        self.assertEqual(compared["baseline_status"], "regressed")
        self.assertGreaterEqual(len(compared["regressions"]), 2)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger" / "eval_baselines" / "schema_compliance.json"
            written = save_eval_baseline(current, path)
            loaded = load_eval_baseline(written)
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertNotIn("person@example.com", written.read_text(encoding="utf-8"))
            self.assertEqual(loaded["pass_rate"], 0.5)
        self.assertFalse(
            str(resolve_baseline_dir().resolve()).startswith(str(Path("ledger").resolve()))
        )

    def test_runner_grades_suite_and_scoreboard(self) -> None:
        def fake_doctor(*_args: object, **_kwargs: object) -> dict:
            return {
                "status": "ready",
                "ready_local_slots": [],
                "ready_cloud_slots": ["slot_a"],
                "slot_diagnostics": [],
                "usage_snapshot": {"models": []},
            }

        def fake_loop(_prompt: str, _input: str, **_kwargs: object) -> dict:
            return {
                "status": "ok",
                "agreement_status": "agreed",
                "drafter": {"status": "ok", "latency_ms": 12, "output_text": _CLAMP},
                "mismatch_checker": {"status": "ok", "parsed_json": _VERDICT},
                "gates": {"passed": True},
                "metrics": {},
                "rl_trajectory_record": {"reward_signal": 1.0},
            }

        report = run_eval_sweep(
            benchmark=True,
            suite_id="surgical_edit",
            explicit_slots=["slot_a"],
            models_catalog={"models": [{"model_id": "slot_a", "secret_ref": None}]},
            secrets_catalog={"adapters": []},
            doctor_runner=fake_doctor,
            gate_loop_runner=fake_loop,
        )
        self.assertEqual(report["benchmark"]["pass_rate"], 1.0)
        card = format_actionable_scoreboard(report)
        self.assertIn("Golden benchmark surgical_edit", card)


class QuotaPolishTests(unittest.TestCase):
    def tearDown(self) -> None:
        reset_shared_governor(None)

    def test_duration_http_date_pid_temp_and_ledger_isolation(self) -> None:
        parsed = parse_quota_headers(
            {"Retry-After": "6s", "X-RateLimit-Reset-Requests": "1m30s"}, _PATTERNS
        )
        self.assertEqual(parsed["retry_after_seconds"], 6)
        self.assertEqual(parsed["reset_value"], 90)
        self.assertEqual(
            parse_quota_headers({"Retry-After": "500ms"}, _PATTERNS)["retry_after_seconds"], 1
        )
        self.assertEqual(
            parse_quota_headers({"Retry-After": "2m"}, _PATTERNS)["retry_after_seconds"], 120
        )
        moment = datetime(2015, 10, 21, 7, 28, 0, tzinfo=UTC)
        dated = parse_quota_headers(
            {"Retry-After": "Wed, 21 Oct 2015 07:28:30 GMT"}, _PATTERNS, now=moment
        )
        self.assertEqual(dated["retry_after_seconds"], 30)
        opaque = parse_quota_headers({"Retry-After": "soon"}, _PATTERNS)
        self.assertIsNone(opaque["retry_after_seconds"])
        policy = AimdPolicy(1, 0.5, 1, 4, 30, _PATTERNS)
        self.assertEqual(cooldown_seconds(opaque, policy, 0.0), 30.0)
        live = Path("ledger/quota_state.json")
        before = live.read_bytes() if live.is_file() else None
        resolved = resolve_quota_state_path()
        self.assertNotEqual(resolved.resolve(), (Path.cwd() / live).resolve())
        atomic_write_quota_state(resolved, {"version": 1, "buckets": {}})
        shared_governor().status()
        after = live.read_bytes() if live.is_file() else None
        self.assertEqual(before, after)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "quota_state.json"
            seen: dict[str, str] = {}
            real_replace = os.replace

            def _spy(src: str, dst: str) -> None:
                seen["src"] = Path(src).name
                real_replace(src, dst)

            with patch("adapters.quota_parts.state.os.replace", _spy):
                atomic_write_quota_state(target, {"version": 1, "buckets": {}})
            self.assertEqual(seen["src"], f"quota_state.json.{os.getpid()}.tmp")
        self.assertIn("shared_governor", adapters.__all__)
        self.assertTrue(callable(adapters.shared_governor))


class GateOutputAndRoadmapTests(unittest.TestCase):
    def tearDown(self) -> None:
        configure_gate_output(verbose=False)

    def test_compact_summary_verbose_hits_and_ranking(self) -> None:
        self.assertTrue(_build_cli_parser().parse_args(["--verbose"]).verbose)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "clean.py").write_text("value = 1\n", encoding="utf-8")
            (root / "dirty.py").write_text("sample_delta = 1\n", encoding="utf-8")
            gate = {
                "check_id": "anti_hardcoding_gate",
                "target_scope": ["clean.py", "dirty.py"],
                "patterns": ["sample_delta\\s*="],
            }
            configure_gate_output(verbose=False)
            compact = StringIO()
            with redirect_stdout(compact):
                self.assertTrue(_run_regex_exclusion_gate(gate, root))
            text = compact.getvalue()
            self.assertIn("PASS anti_hardcoding_gate (1 files)", text)
            self.assertIn("HIT anti_hardcoding_gate", text)
            self.assertIn("dirty.py", text)
            self.assertNotIn("clean.py", text)
            configure_gate_output(verbose=True)
            verbose = StringIO()
            with redirect_stdout(verbose):
                _run_regex_exclusion_gate(gate, root)
            self.assertIn("clean.py", verbose.getvalue())
        forward = json.loads(Path("catalogs/roadmap.json").read_text(encoding="utf-8"))
        completed, completed_err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        self.assertIsNone(completed_err)
        assert completed is not None
        open_ids = {item["slice_id"] for item in forward["slices"]}
        done = {item["slice_id"]: item for item in completed["completed_slices"]}
        self.assertNotIn("adaptive-quota-and-concurrency-governor", open_ids)
        self.assertEqual(done["adaptive-quota-and-concurrency-governor"]["pr_ref"], "#116")
        self.assertEqual(
            done["adaptive-quota-and-concurrency-governor"]["merged_commit"],
            "e04afd7e342b2514617f05606159b0e7bf48bc82",
        )
        selected = select_next_roadmap_slice(Path("."), include_in_progress=True)
        planned = select_next_roadmap_slice(Path("."))
        self.assertIn(selected["selected_slice"]["slice_id"], open_ids)
        self.assertIn(
            selected["selected_slice"]["priority_tier"], {"immediate", "near_term", "later"}
        )
        self.assertEqual(
            planned["selected_slice"]["slice_id"],
            selected["selected_slice"]["slice_id"],
        )
