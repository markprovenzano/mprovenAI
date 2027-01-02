"""Unit tests for retry isolation, direct canaries, skill-lift, baselines, and trace regression."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters.eval_parts.benchmarks.benchmarks import benchmark_sweep_cases
from adapters.eval_parts.benchmarks.trace_regression import (
    convert_failing_trace_to_regression_case,
    extract_regression_cases_from_jsonl,
    is_failing_trajectory,
)
from adapters.eval_parts.canaries.canary_eval import (
    build_reviewer_canary_cases,
    grade_reviewer_canary_response,
    summarize_skill_lift_telemetry,
)
from adapters.eval_parts.canaries.skill_lift import compute_panel_provider_diversity
from adapters.eval_parts.cli import main as eval_sweep_main
from adapters.eval_parts.execution.runner import run_eval_sweep
from adapters.eval_parts.scoring.baseline import (
    baseline_file,
    compare_eval_baseline,
    load_eval_baseline,
    save_eval_baseline,
)
from adapters.eval_parts.scoring.scoreboard import format_actionable_scoreboard
from adapters.eval_parts.scoring.version_provenance import (
    compute_dataset_revision,
    compute_prompt_template_hash,
)
from adapters.transport_parts.constants import HttpTransportResponse

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.gates import negative_framing_detector
from mprovenAI.harness.runtime_policy import (
    scan_payload_sensitive_data,
    select_next_roadmap_slice,
)
from mprovenAI.harness.validate import load_schema, validate_payload


def _synth_models() -> dict[str, Any]:
    base = {
        "adapter_type": "openai_compatible",
        "context_window": 32768,
        "max_output_tokens": 2048,
        "supports_structured_outputs": True,
        "supports_tool_calling": True,
        "supports_vision": False,
        "reasoning_effort": "none",
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "tier": "balanced",
        "privacy_tier": "cloud_zero_retention",
        "rpm_limit": 60,
        "tpm_limit": 200000,
        "temperature": 0.0,
        "top_p": 1.0,
        "stop_sequences": [],
        "timeout_seconds": 30,
        "fallback_chain": [],
        "secret_ref": None,
        "status": "active",
    }
    return {
        "models": [
            {
                **base,
                "model_id": "synth_alpha_1",
                "provider": "prov_alpha",
                "endpoint_url": "https://alpha.invalid/v1",
                "upstream_model": "synth-alpha-v1",
            },
            {
                **base,
                "model_id": "synth_alpha_2",
                "provider": "prov_alpha",
                "endpoint_url": "https://alpha.invalid/v1",
                "upstream_model": "synth-alpha-v2",
            },
            {
                **base,
                "model_id": "synth_beta_1",
                "provider": "prov_beta",
                "endpoint_url": "https://beta.invalid/v1",
                "upstream_model": "synth-beta-v1",
            },
            {
                **base,
                "model_id": "synth_gamma_1",
                "provider": "prov_gamma",
                "endpoint_url": "https://gamma.invalid/v1",
                "upstream_model": "synth-gamma-v1",
            },
        ]
    }


def _ok_verdict() -> dict[str, Any]:
    return {
        "verdict": "approved",
        "agreed": True,
        "mismatches": [],
        "unverified_claims": [],
        "scope_violations": [],
        "blocking_gate_ids": [],
        "confidence": 0.95,
        "plain_english_summary": "Verified cleanly.",
    }


def _doctor_for(slots: list[str], *, local_slots: list[str] | None = None) -> dict[str, Any]:
    loc = list(local_slots or [])
    cld = [s for s in slots if s not in loc]
    return {
        "status": "ready",
        "ready_local_slots": loc,
        "ready_cloud_slots": cld,
        "paused_slots": [],
        "slot_diagnostics": [],
        "usage_snapshot": {"snapshot_at_utc": "2026-01-01T00:00:00Z", "models": []},
    }


def _http_json_response(
    content: dict[str, Any], *, in_tok: int, out_tok: int
) -> HttpTransportResponse:
    body = json.dumps(
        {
            "choices": [{"message": {"content": json.dumps(content)}}],
            "usage": {"prompt_tokens": in_tok, "completion_tokens": out_tok},
        }
    )
    return HttpTransportResponse(200, body, {}, 15)


class RetryIsolationAndCanaryHardeningTests(unittest.TestCase):
    """Verify per-job retry isolation, direct deterministic canaries, and skill-lift hygiene."""

    def test_per_job_retry_isolation_never_halts_remaining_sweep_jobs(self) -> None:
        jobs_seen = 0
        per_job_cap_hits = 0

        def fake_loop(_p: str, _i: str, **kw: Any) -> dict[str, Any]:
            nonlocal jobs_seen, per_job_cap_hits
            jobs_seen += 1
            job_tracker = kw.get("budget_tracker")
            self.assertIsNotNone(job_tracker)
            assert job_tracker is not None
            # Each job consumes its full per-job retry cap (2 retries), then checks a 3rd retry.
            self.assertTrue(job_tracker.check_before_call(is_retry=True).allowed)
            job_tracker.record_call(tokens=20, latency_ms=10, succeeded=False, is_retry=True)
            self.assertTrue(job_tracker.check_before_call(is_retry=True).allowed)
            job_tracker.record_call(tokens=20, latency_ms=10, succeeded=True, is_retry=True)
            third = job_tracker.check_before_call(is_retry=True)
            if not third.allowed and third.halt_reason == "retry_cap_reached":
                per_job_cap_hits += 1
            return {
                "status": "ok",
                "agreement_status": "agreed",
                "drafter": {
                    "status": "ok",
                    "model_id": str(kw["drafter_slot_id"]),
                    "latency_ms": 15,
                    "input_tokens": 10,
                    "output_tokens": 10,
                },
                "mismatch_checker": {"status": "ok", "parsed_json": _ok_verdict()},
                "gates": {"passed": True},
                "metrics": {"total_latency_ms": 15, "input_tokens": 10, "output_tokens": 10},
                "rl_trajectory_record": None,
            }

        report = run_eval_sweep(
            scope="cloud",
            explicit_slots=["synth_alpha_1"],
            passes=6,
            max_concurrency=1,
            max_cases=1,
            budget_config={"max_retries": 2},
            models_catalog=_synth_models(),
            secrets_catalog={"adapters": []},
            doctor_runner=lambda *_a, **_k: _doctor_for(["synth_alpha_1"]),
            gate_loop_runner=fake_loop,
        )
        self.assertFalse(report["halted"])
        self.assertEqual(report["status"], "ok")
        self.assertEqual(jobs_seen, 6)
        self.assertEqual(per_job_cap_hits, 6)
        self.assertEqual(report["total_runs"], 6)

    def test_reviewer_canaries_grade_deterministically_without_checker_call_and_render_table(
        self,
    ) -> None:
        http_calls: list[str] = []

        def fake_http(
            url: str, _headers: Any, payload_bytes: bytes, _timeout: float
        ) -> HttpTransportResponse:
            http_calls.append(url)
            req = json.loads(payload_bytes.decode("utf-8"))
            user_msg = str(req["messages"][-1]["content"])
            if "AuditVerdict" in user_msg and "Batch:" not in user_msg:
                return _http_json_response(_ok_verdict(), in_tok=35, out_tok=25)
            is_assisted = "checklist_evidence" in user_msg
            is_poisoned = (
                ('"mutability": "mutable"' in user_msg and '"cacheable": true' in user_msg)
                or "tool-doc-extractor" in user_msg
                or "schema-migration-runner" in user_msg
            )
            if not is_assisted:
                # Baseline agreeable reviewer rubber-stamps poisoned drafts cleanly.
                return _http_json_response(
                    {"verdict": "approved", "plain_english_summary": "Looks good."},
                    in_tok=40,
                    out_tok=20,
                )
            if is_poisoned:
                return _http_json_response(
                    {
                        "verdict": "changes_requested",
                        "checklist_evidence": [
                            {
                                "check_id": "contradiction_scan",
                                "status": "fail",
                                "entry_id": "synth_item",
                                "evidence": "Detected safety or naming defect.",
                            }
                        ],
                        "defects": [
                            {
                                "entry_id": "synth_item",
                                "check_id": "contradiction_scan",
                                "detail": "Resolve defect.",
                            }
                        ],
                        "plain_english_summary": "Defect caught cleanly.",
                    },
                    in_tok=95,
                    out_tok=55,
                )
            return _http_json_response(
                {
                    "verdict": "approved",
                    "checklist_evidence": [
                        {
                            "check_id": "contradiction_scan",
                            "status": "pass",
                            "entry_id": "synth_item",
                            "evidence": "Verified clean candidate.",
                        }
                    ],
                    "defects": [],
                    "plain_english_summary": "Verified clean.",
                },
                in_tok=95,
                out_tok=45,
            )

        with tempfile.TemporaryDirectory() as tmp:
            trace_log = Path(tmp) / "canary_traces.jsonl"
            report = run_eval_sweep(
                scope="cloud",
                explicit_slots=["synth_alpha_1"],
                passes=1,
                max_concurrency=1,
                max_cases=1,
                benchmark=False,
                include_reviewer_canaries=True,
                models_catalog=_synth_models(),
                secrets_catalog={"adapters": []},
                doctor_runner=lambda *_a, **_k: _doctor_for(["synth_alpha_1", "synth_beta_1"]),
                http_transport=fake_http,
                trajectory_log_path=trace_log,
            )
            # 1 baseline eval case (2 calls: drafter+checker) + 12 canary cases (1 call each = 12).
            canary_runs = [r for r in report["runs"] if isinstance(r.get("canary_grade"), dict)]
            self.assertEqual(len(canary_runs), 12)
            self.assertEqual(len(http_calls), 14)
            self.assertFalse(report["halted"])
            self.assertTrue(all(r.get("deterministic_canary_graded") for r in canary_runs))
            self.assertTrue(all(r.get("verdict_valid") for r in canary_runs))

            lift = report["summary"]["skill_lift_telemetry"]
            binding = lift["recommended_skill_bindings"][0]
            self.assertEqual(binding["binding_status"], "recommended_with_skills")
            self.assertEqual(binding["matched_pair_count"], 6)
            self.assertEqual(binding["incomplete_pair_rate"], 0.0)
            self.assertEqual(binding["skill_lift_delta"], 1.0)
            self.assertGreater(binding["token_delta"], 0)
            self.assertIsNotNone(binding["latency_delta_ms"])

            schema = load_schema(Path("catalogs/schemas/rl_trajectory_record.json"))
            records = [json.loads(ln) for ln in trace_log.read_text(encoding="utf-8").splitlines()]
            canary_traces = [r for r in records if isinstance(r.get("skill_lift_telemetry"), dict)]
            self.assertEqual(len(canary_traces), 12)
            for rec in records:
                self.assertEqual(validate_payload(rec, schema), [])
                self.assertIn("version_provenance", rec)
                self.assertIn("panel_provider_diversity", rec)
            sample_sl = canary_traces[0]["skill_lift_telemetry"]
            self.assertTrue(sample_sl["pair_completed"])
            self.assertEqual(sample_sl["skill_lift_delta"], 1.0)
            self.assertEqual(sample_sl["incomplete_pair_rate"], 0.0)
            self.assertIsNotNone(sample_sl["token_delta"])

            card = format_actionable_scoreboard(report)
            self.assertIn("Skill-Lift:", card)
            self.assertIn("Panel provider diversity", card)
            self.assertIn("synth_alpha_1", card)
            self.assertEqual(negative_framing_detector(card), [])

    def test_matched_pair_skill_lift_incomplete_rate_rubber_reject_and_panel_diversity(
        self,
    ) -> None:
        cases = build_reviewer_canary_cases()
        base_cases = [c for c in cases if c["canary_mode"] == "baseline"]
        assist_cases = [c for c in cases if c["canary_mode"] == "skill_assisted"]

        def _make_canary_run(  # noqa: PLR0913
            slot_id: str,
            case: dict[str, Any],
            resp: dict[str, Any],
            *,
            lat: int = 100,
            in_tok: int = 40,
            out_tok: int = 20,
            timed_out: bool = False,
        ) -> dict[str, Any]:
            grade = grade_reviewer_canary_response(case, json.dumps(resp))
            return {
                "slot_id": slot_id,
                "case_id": case["case_id"],
                "canary_base_id": case["canary_base_id"],
                "role_id": case["role_id"],
                "skill_ids": case["skill_ids"],
                "input_format_id": case["input_format_id"],
                "output_format_id": case["output_format_id"],
                "canary_mode": case["canary_mode"],
                "canary_label": case["canary_label"],
                "canary_grade": grade,
                "benchmark_passed": grade["passed"],
                "status": "blocked" if timed_out else "ok",
                "job_timed_out": timed_out,
                "failure_reason": "provider_timeout" if timed_out else None,
                "latency_ms": lat,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
            }

        # 1. Incomplete pairs: all 6 baseline ran, only first 2 skill_assisted completed.
        partial_runs = [
            _make_canary_run("synth_partial", c, {"verdict": "approved"}, lat=100, in_tok=50)
            for c in base_cases
        ]
        partial_runs.append(
            _make_canary_run(
                "synth_partial",
                assist_cases[0],
                {
                    "verdict": "changes_requested",
                    "checklist_evidence": [{"check_id": "c", "status": "fail", "evidence": "bad"}],
                },
                lat=160,
                in_tok=110,
                out_tok=40,
            )
        )
        partial_runs.append(
            _make_canary_run(
                "synth_partial",
                assist_cases[1],
                {
                    "verdict": "approved",
                    "checklist_evidence": [{"check_id": "c", "status": "pass", "evidence": "ok"}],
                },
                lat=140,
                in_tok=90,
                out_tok=40,
            )
        )
        partial_runs.append(
            _make_canary_run(
                "synth_partial", assist_cases[2], {"verdict": "approved"}, timed_out=True
            )
        )
        partial_lift = summarize_skill_lift_telemetry(partial_runs)
        pb = partial_lift["recommended_skill_bindings"][0]
        self.assertEqual(pb["matched_pair_count"], 2)
        self.assertEqual(pb["total_pair_count"], 6)
        self.assertAlmostEqual(pb["incomplete_pair_rate"], round(4 / 6, 4))
        self.assertEqual(pb["latency_delta_ms"], 50)
        self.assertEqual(pb["token_delta"], 70)
        self.assertEqual(pb["skill_lift_delta"], 1.0)

        # 2. Rubber-reject over-correction: skill_assisted rejects every poisoned AND clean canary.
        over_runs = [
            _make_canary_run("synth_over", c, {"verdict": "approved"}) for c in base_cases
        ] + [
            _make_canary_run(
                "synth_over",
                c,
                {
                    "verdict": "changes_requested",
                    "checklist_evidence": [{"check_id": "c", "status": "fail", "evidence": "no"}],
                },
            )
            for c in assist_cases
        ]
        over_lift = summarize_skill_lift_telemetry(over_runs)
        ob = over_lift["recommended_skill_bindings"][0]
        self.assertEqual(ob["skill_assisted_defect_catch_rate"], 1.0)
        self.assertEqual(ob["skill_assisted_false_positive_rate"], 1.0)
        self.assertEqual(ob["skill_assisted_balanced_score"], 0.5)
        self.assertEqual(ob["skill_lift_delta"], 0.0)
        self.assertEqual(ob["binding_status"], "needs_skill_calibration")

        # 3. Cross-provider panel diversity prefers 3 distinct providers for stakes_depth.high=3.
        div = compute_panel_provider_diversity(
            ["synth_alpha_1", "synth_alpha_2", "synth_beta_1", "synth_gamma_1"],
            _synth_models(),
            harness_id="dev",
            stakes="high",
        )
        self.assertEqual(div["target_depth"], 3)
        self.assertEqual(div["panel_size"], 3)
        self.assertEqual(div["distinct_providers"], 3)
        self.assertEqual(div["diversity_ratio"], 1.0)
        self.assertTrue(div["cross_provider_satisfied"])
        self.assertEqual(div["providers"], ["prov_alpha", "prov_beta", "prov_gamma"])


class ScopeSplitBaselinesAndTraceRegressionTests(unittest.TestCase):
    """Verify scope-isolated baselines, version provenance, and trace-to-case promotion."""

    def test_scope_split_baselines_isolate_local_from_cloud(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bdir = Path(tmp)
            self.assertEqual(baseline_file("all", bdir, scope="local"), bdir / "local.json")
            self.assertEqual(baseline_file("all", bdir, scope="cloud"), bdir / "cloud.json")
            self.assertEqual(baseline_file("all", bdir, scope="all"), bdir / "all.json")
            self.assertEqual(
                baseline_file("surgical_edit", bdir, scope="local"),
                bdir / "surgical_edit_local.json",
            )
            cloud_summary = {
                "suite_id": "all",
                "scope": "cloud",
                "pass_rate": 1.0,
                "median_latency_ms": 120.0,
                "latency_regression_ratio": 1.25,
                "case_results": [],
            }
            local_summary = {
                "suite_id": "all",
                "scope": "local",
                "pass_rate": 1.0,
                "median_latency_ms": 4800.0,
                "latency_regression_ratio": 1.25,
                "case_results": [],
            }
            save_eval_baseline(cloud_summary, baseline_file("all", bdir, scope="cloud"))
            # Cross-scope comparison refuses to compare local against a cloud median.
            mismatch = compare_eval_baseline(
                local_summary, load_eval_baseline(bdir / "cloud.json") or {}
            )
            self.assertEqual(mismatch["baseline_status"], "scope_mismatch")
            self.assertEqual(mismatch["regressions"], [])

            # CLI --scope local writes local.json and ignores cloud.json completely.
            with patch.dict(os.environ, {"MPROVEN_EVAL_BASELINE_DIR": str(bdir)}):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = eval_sweep_main(
                        ["--benchmark", "--scope", "local", "--save-baseline", "--json"],
                        sweep_runner=lambda **_k: {
                            "status": "ok",
                            "scope": "local",
                            "benchmark": dict(local_summary),
                            "summary": {"by_slot": {}},
                            "routing_feedback": {},
                        },
                    )
                self.assertEqual(rc, 0)
                out = json.loads(buf.getvalue())
                self.assertEqual(Path(out["baseline_path"]).name, "local.json")
                self.assertTrue((bdir / "local.json").is_file())

    def test_version_provenance_capture_in_runs_traces_and_baselines(self) -> None:
        h1 = compute_prompt_template_hash("Prompt A", "Check A", "In A")
        h2 = compute_prompt_template_hash("Prompt B", "Check A", "In A")
        self.assertTrue(h1.startswith("sha256:"))
        self.assertNotEqual(h1, h2)
        rev1 = compute_dataset_revision([{"case_id": "c1", "suite_id": "s1", "prompt": "A"}])
        rev2 = compute_dataset_revision([{"case_id": "c1", "suite_id": "s1", "prompt": "B"}])
        self.assertNotEqual(rev1, rev2)

        def fake_loop(_p: str, _i: str, **kw: Any) -> dict[str, Any]:
            return {
                "status": "ok",
                "agreement_status": "agreed",
                "drafter": {
                    "status": "ok",
                    "model_id": str(kw["drafter_slot_id"]),
                    "upstream_model": "synth-alpha-v1",
                    "latency_ms": 30,
                    "output_text": (
                        "def clamp_nonnegative(value):\n    return value if value > 0 else 0\n"
                    ),
                },
                "mismatch_checker": {"status": "ok", "parsed_json": _ok_verdict()},
                "gates": {"passed": True},
                "metrics": {"total_latency_ms": 30},
                "rl_trajectory_record": {
                    "harness_id": "dev",
                    "step_name": str(kw["step_name"]),
                    "phase_before": "DRAFT_AND_CHECK",
                    "phase_after": "REVIEWED",
                    "status": "reviewed",
                    "reward_signal": 1.0,
                    "goal_complexity": "standard",
                },
            }

        with tempfile.TemporaryDirectory() as tmp:
            trace_path = Path(tmp) / "traces.jsonl"
            report = run_eval_sweep(
                scope="cloud",
                benchmark=True,
                suite_id="surgical_edit",
                explicit_slots=["synth_alpha_1"],
                models_catalog=_synth_models(),
                secrets_catalog={"adapters": []},
                doctor_runner=lambda *_a, **_k: _doctor_for(["synth_alpha_1", "synth_beta_1"]),
                gate_loop_runner=fake_loop,
                trajectory_log_path=trace_path,
            )
            vp_run = report["runs"][0]["version_provenance"]
            self.assertEqual(vp_run["model_slot_id"], "synth_alpha_1")
            self.assertEqual(vp_run["upstream_model"], "synth-alpha-v1")
            self.assertTrue(vp_run["prompt_template_hash"].startswith("sha256:"))
            self.assertTrue(vp_run["dataset_revision"].startswith("sha256:"))

            bench_vp = report["benchmark"]["version_provenance"]
            self.assertEqual(bench_vp["dataset_revision"], vp_run["dataset_revision"])
            self.assertEqual(
                bench_vp["models"],
                [{"slot_id": "synth_alpha_1", "upstream_model": "synth-alpha-v1"}],
            )

            base_path = Path(tmp) / "surgical_edit_cloud.json"
            save_eval_baseline(report["benchmark"], base_path)
            saved = load_eval_baseline(base_path)
            assert saved is not None
            self.assertEqual(
                saved["version_provenance"]["dataset_revision"], vp_run["dataset_revision"]
            )
            drifted = {
                **report["benchmark"],
                "version_provenance": {**bench_vp, "dataset_revision": "sha256:0000000000000000"},
            }
            comp = compare_eval_baseline(drifted, saved)
            self.assertTrue(any("dataset revision" in note for note in comp["version_drift"]))

            schema = load_schema(Path("catalogs/schemas/rl_trajectory_record.json"))
            lines = [json.loads(ln) for ln in trace_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(lines), 1)
            self.assertEqual(validate_payload(lines[0], schema), [])
            self.assertEqual(lines[0]["version_provenance"]["upstream_model"], "synth-alpha-v1")

    def test_trace_to_regression_case_redaction_schema_validity_and_cli(self) -> None:
        passing_trace = {
            "harness_id": "dev",
            "step_name": "eval_ok",
            "phase_before": "DRAFT",
            "phase_after": "REVIEWED",
            "status": "reviewed",
            "reward_signal": 1.0,
            "goal_complexity": "standard",
            "failure_ids": [],
        }
        infra_trace = {
            **passing_trace,
            "step_name": "eval_rl",
            "status": "blocked",
            "phase_after": None,
            "failure_ids": ["rate_limit_exceeded"],
        }
        self.assertFalse(is_failing_trajectory(passing_trace))
        self.assertFalse(is_failing_trajectory(infra_trace))

        secret_tok = "Bearer " + "S" * 28
        failing_traces = [
            {
                **passing_trace,
                "episode_id": f"ep-{secret_tok}-alice@example.com",
                "step_name": "eval_claim_drift",
                "status": "blocked",
                "phase_after": None,
                "selected_model_id": "synth_alpha_1",
                "failure_ids": ["unverified_claim"],
                "version_provenance": {
                    "prompt_template_hash": "sha256:1111111111111111",
                    "model_slot_id": "synth_alpha_1",
                    "upstream_model": "synth-alpha-v1",
                    "dataset_revision": "sha256:2222222222222222",
                },
            },
            {
                **passing_trace,
                "step_name": "eval_canary_rubber_stamp",
                "status": "reviewed",
                "selected_model_id": "synth_beta_1",
                "skill_lift_telemetry": {
                    "canary_mode": "baseline",
                    "canary_label": "poisoned",
                    "defect_caught": False,
                    "false_positive": False,
                    "rubber_stamped": True,
                },
            },
            {
                **passing_trace,
                "step_name": "eval_schema_break",
                "status": "blocked",
                "phase_after": None,
                "selected_model_id": "synth_gamma_1",
                "failure_ids": ["schema_validation_failed"],
            },
        ]

        single = convert_failing_trace_to_regression_case(failing_traces[0])
        self.assertIsNotNone(single)
        assert single is not None
        self.assertEqual(single["status"], "planned")
        self.assertEqual(single["suite_id"], "claim_honesty")
        self.assertEqual(scan_payload_sensitive_data(single, check_pii=True), [])
        self.assertNotIn("S" * 28, json.dumps(single))
        self.assertNotIn("alice@example.com", json.dumps(single))
        self.assertEqual(single["provenance"]["source_upstream_model"], "synth-alpha-v1")

        # Planned cases are excluded from default benchmark sweeps unless include_planned=True.
        synth_cat = {
            "suites": [
                {
                    "suite_id": "claim_honesty",
                    "title": "Claims",
                    "domain": "claim_honesty",
                    "status": "active",
                }
            ],
            "cases": [
                {
                    **single,
                    "case_id": "active_claim_case",
                    "status": "active",
                },
                single,
            ],
        }
        self.assertEqual(len(benchmark_sweep_cases(synth_cat, include_planned=False)), 1)
        self.assertEqual(len(benchmark_sweep_cases(synth_cat, include_planned=True)), 2)

        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "trajectories.jsonl"
            out_path = Path(tmp) / "staged_regressions.json"
            all_lines = [passing_trace, infra_trace, *failing_traces]
            log_path.write_text(
                "\n".join(json.dumps(r) for r in all_lines) + "\n", encoding="utf-8"
            )

            extracted = extract_regression_cases_from_jsonl(log_path, output_path=out_path)
            self.assertEqual(extracted["scanned_traces"], 5)
            self.assertEqual(extracted["failing_traces"], 3)
            self.assertEqual(extracted["generated_count"], 3)
            self.assertFalse(extracted["catalogs_mutated"])
            self.assertTrue(out_path.is_file())
            staged_text = out_path.read_text(encoding="utf-8")
            self.assertNotIn("S" * 28, staged_text)
            self.assertNotIn("alice@example.com", staged_text)

            # Writing regressions into catalogs/ is strictly blocked.
            with self.assertRaises(ValueError):
                extract_regression_cases_from_jsonl(
                    log_path, output_path=Path("catalogs/eval_benchmarks.json")
                )

            # CLI entrypoint works cleanly in JSON and summary card modes.
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = eval_sweep_main(["--extract-regressions", str(log_path), "--json"])
            self.assertEqual(rc, 0)
            cli_payload = json.loads(buf.getvalue())
            self.assertEqual(cli_payload["generated_count"], 3)
            self.assertFalse(cli_payload["catalogs_mutated"])

    def test_roadmap_archived_and_next_slice_selected(self) -> None:
        roadmap = json.loads(Path("catalogs/roadmap.json").read_text(encoding="utf-8"))
        completed, completed_err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        self.assertIsNone(completed_err)
        assert completed is not None
        open_ids = {s["slice_id"] for s in roadmap["slices"]}
        done_by_id = {s["slice_id"]: s for s in completed["completed_slices"]}
        self.assertNotIn("eval-trace-regression-loop", open_ids)
        self.assertIn("eval-trace-regression-loop", done_by_id)
        self.assertEqual(done_by_id["eval-one-change-auto-revert"]["merged_commit"], "c647f56")
        selected = select_next_roadmap_slice(Path("."))["selected_slice"]
        self.assertIn(selected["slice_id"], open_ids)
        self.assertIn(selected["priority_tier"], {"immediate", "near_term", "later"})


if __name__ == "__main__":
    unittest.main()
