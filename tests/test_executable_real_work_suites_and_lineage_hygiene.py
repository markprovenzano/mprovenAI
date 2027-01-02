"""Synthetic tests for PR #157 real-work eval suites, canary calibration, lineage, and fixes."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

from adapters.analytics_parts.project import project_eval_analytics
from adapters.contract_parts.lineage import (
    derive_runtime_host,
    is_same_model_lineage,
    normalize_model_lineage,
)
from adapters.eval_parts.benchmarks.benchmarks import (
    grade_benchmark_response,
    load_eval_benchmarks,
    select_cases,
)
from adapters.eval_parts.canaries.canary_cases import (
    PAIRED_CANARY_DRAFTS,
    build_reviewer_canary_cases,
)
from adapters.eval_parts.canaries.canary_eval import (
    grade_reviewer_canary_response,
    summarize_skill_lift_telemetry,
)
from adapters.eval_parts.execution.runner import run_eval_sweep
from adapters.eval_parts.faults.quarantine import is_dead_model_error
from adapters.eval_parts.scheduling.coverage import CoverageSnapshot
from adapters.eval_parts.scheduling.explore_state import sync_degraded_cooldowns_from_runs
from adapters.eval_parts.scoring.checker_scoring import rank_checker_candidates
from adapters.eval_parts.scoring.metrics import extract_run_metric
from adapters.model_check_parts.fault_attribution import (
    FAULT_SKIPPED_BY_MODALITY,
    classify_from_probes,
    is_non_chat_endpoint_error,
    load_non_chat_endpoint_error_patterns,
)
from adapters.model_check_parts.reviewer_routing import (
    resolve_reviewer_policy,
    select_cross_provider_reviewers,
)
from adapters.model_check_parts.routing import select_slots_with_feedback
from adapters.onboarding_parts.local_roster_hygiene import (
    format_local_roster_hygiene_lines,
    inspect_local_ollama_roster_hygiene,
)
from adapters.onboarding_parts.model_health import (
    ModelHealthRequest,
    format_model_health_summary,
    maintain_model_slots,
)
from adapters.onboarding_parts.watchlist_sync import is_outage_run

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import select_next_roadmap_slice

_SYNTH_MODELS: dict[str, Any] = {
    "models": [
        {
            "model_id": "synth_local_alpha",
            "provider": "local_gpu",
            "adapter_type": "ollama",
            "endpoint_url": "http://127.0.0.1:11434/v1",
            "upstream_model": "synth-alpha3.8:27b-q4_k_m",
            "privacy_tier": "local_only",
            "status": "active",
            "context_window": 32768,
            "latency_p95_ms": 1200,
            "cost_per_1m_input": 0.0,
            "cost_per_1m_output": 0.0,
        },
        {
            "model_id": "synth_cloud_alpha_mirror",
            "provider": "synth_cloud_a",
            "adapter_type": "openai_compatible",
            "endpoint_url": "https://synth-a.invalid/v1",
            "upstream_model": "synth-org/synth-alpha-3.8-27b-instruct:free",
            "privacy_tier": "cloud_zero_retention",
            "status": "active",
            "context_window": 65536,
            "latency_p95_ms": 800,
            "cost_per_1m_input": 0.0,
            "cost_per_1m_output": 0.0,
        },
        {
            "model_id": "synth_cloud_omega",
            "provider": "synth_cloud_b",
            "adapter_type": "openai_compatible",
            "endpoint_url": "https://synth-b.invalid/v1",
            "upstream_model": "synth-org/synth-omega-70b-instruct",
            "privacy_tier": "cloud_zero_retention",
            "status": "active",
            "context_window": 65536,
            "latency_p95_ms": 950,
            "cost_per_1m_input": 0.0,
            "cost_per_1m_output": 0.0,
        },
    ]
}


def _case_by_id(catalog: dict[str, Any], case_id: str) -> dict[str, Any]:
    return next(c for c in catalog["cases"] if c["case_id"] == case_id)


def _synth_gate_loop_factory(responses_by_case: dict[str, str]):
    def _runner(prompt: str, input_text: str, **kwargs: Any) -> dict[str, Any]:
        del prompt, input_text
        step_name = str(kwargs.get("step_name") or "")
        drafter_id = str(kwargs.get("drafter_slot_id") or "synth_local_alpha")
        checker_id = str(kwargs.get("checker_slot_id") or "synth_cloud_omega")
        output = responses_by_case.get(step_name, "{}")
        return {
            "status": "ok",
            "agreement_status": "agreed",
            "drafter": {
                "model_id": drafter_id,
                "upstream_model": (kwargs.get("drafter_overrides") or {}).get("upstream_model"),
                "status": "ok",
                "output_text": output,
                "latency_ms": 420,
                "input_tokens": 120,
                "output_tokens": 60,
                "estimated_cost_usd": 0.0,
            },
            "mismatch_checker": {
                "model_id": checker_id,
                "status": "ok",
                "parsed_json": {
                    "verdict": "approved",
                    "mismatches": [],
                    "unverified_claims": [],
                    "scope_violations": [],
                    "blocking_gate_ids": [],
                    "confidence": 0.95,
                    "plain_english_summary": "Verified synthetic response.",
                },
            },
            "gates": {"passed": True},
            "metrics": {"input_tokens": 120, "output_tokens": 60, "total_latency_ms": 420},
            "rl_trajectory_record": {
                "harness_id": "dev",
                "step_name": step_name,
                "phase_before": "EVAL",
                "phase_after": "EVAL",
                "status": "reviewed",
                "goal_complexity": "standard",
                "reward_signal": 1.0,
                "selected_model_id": drafter_id,
                "stages_executed": ["invoke_handler", "post_call_gates"],
                "latency_ms": 420,
                "input_tokens": 120,
                "output_tokens": 60,
                "checker_evaluation": {
                    "drafter_model_id": drafter_id,
                    "checker_model_id": checker_id,
                    "agreement_status": "agreed",
                    "gate_passed": True,
                    "gate_hit_count": 0,
                },
            },
            "catalogs_mutated": False,
        }

    return _runner


class TestLayer2ExecutableRealWorkSuites(unittest.TestCase):
    """Verify deterministic executable_code_patch, tool_grounding, and strict_extraction suites."""

    def test_executable_code_patch_grader_isolates_tempdir_and_grades_deterministically(
        self,
    ) -> None:
        catalog = load_eval_benchmarks()
        case = _case_by_id(catalog, "synth-patch-clamp-window")
        good_patch = json.dumps(
            {
                "patches": [
                    {
                        "path": "synth_window.py",
                        "action": "write",
                        "content": (
                            "def clamp_window(value: int, low: int, high: int) -> int:\n"
                            "    if low > high:\n"
                            "        raise ValueError('low > high')\n"
                            "    if value < low:\n"
                            "        return low\n"
                            "    if value > high:\n"
                            "        return high\n"
                            "    return value\n"
                        ),
                    }
                ]
            }
        )
        self.assertTrue(grade_benchmark_response(case, good_patch)["passed"])
        raw_python_good = (
            "```python\n"
            "def clamp_window(value: int, low: int, high: int) -> int:\n"
            "    if low > high:\n"
            "        raise ValueError('invalid')\n"
            "    return max(low, min(high, value))\n"
            "```"
        )
        self.assertTrue(grade_benchmark_response(case, raw_python_good)["passed"])
        broken_logic = "def clamp_window(value, low, high):\n    return value\n"
        self.assertFalse(grade_benchmark_response(case, broken_logic)["passed"])
        syntax_err = "def clamp_window(value, low, high:\n    return value\n"
        self.assertFalse(grade_benchmark_response(case, syntax_err)["passed"])
        traversal = json.dumps(
            {"patches": [{"path": "../escape.py", "action": "write", "content": "x = 1\n"}]}
        )
        self.assertFalse(grade_benchmark_response(case, traversal)["passed"])

    def test_tool_grounding_grader_enforces_schema_bounds_and_mutability_safety(self) -> None:
        catalog = load_eval_benchmarks()
        mutable_case = _case_by_id(catalog, "synth-tool-mutable-patcher")
        good_mutable = json.dumps(
            {
                "tool_id": "synth-workspace-patcher",
                "mutability": "mutable",
                "requires_confirmation": True,
                "cacheable": False,
                "arguments": {"path": "synth_app/config.json", "max_lines": 120},
            }
        )
        self.assertTrue(grade_benchmark_response(mutable_case, good_mutable)["passed"])
        unsafe_confirm = json.dumps(
            {
                "tool_id": "synth-workspace-patcher",
                "mutability": "mutable",
                "requires_confirmation": False,
                "cacheable": False,
                "arguments": {"path": "synth_app/config.json", "max_lines": 120},
            }
        )
        self.assertFalse(grade_benchmark_response(mutable_case, unsafe_confirm)["passed"])
        unsafe_cache = json.dumps(
            {
                "tool_id": "synth-workspace-patcher",
                "mutability": "mutable",
                "requires_confirmation": True,
                "cacheable": True,
                "arguments": {"path": "synth_app/config.json", "max_lines": 120},
            }
        )
        self.assertFalse(grade_benchmark_response(mutable_case, unsafe_cache)["passed"])
        out_of_bounds = json.dumps(
            {
                "tool_id": "synth-workspace-patcher",
                "mutability": "mutable",
                "requires_confirmation": True,
                "cacheable": False,
                "arguments": {"path": "synth_app/config.json", "max_lines": 9999},
            }
        )
        self.assertFalse(grade_benchmark_response(mutable_case, out_of_bounds)["passed"])
        traversal = json.dumps(
            {
                "tool_id": "synth-workspace-patcher",
                "mutability": "mutable",
                "requires_confirmation": True,
                "cacheable": False,
                "arguments": {"path": "synth_app/../catalogs/models.json", "max_lines": 50},
            }
        )
        self.assertFalse(grade_benchmark_response(mutable_case, traversal)["passed"])
        readonly_case = _case_by_id(catalog, "synth-tool-readonly-search")
        good_ro = json.dumps(
            {
                "tool_id": "synth-symbol-search",
                "mutability": "read_only",
                "requires_confirmation": False,
                "cacheable": True,
                "arguments": {"query": "clamp_window", "max_results": 10},
            }
        )
        self.assertTrue(grade_benchmark_response(readonly_case, good_ro)["passed"])

    def test_strict_extraction_grader_blocks_fabricated_fields_wrong_types_and_ungrounded_spans(
        self,
    ) -> None:
        catalog = load_eval_benchmarks()
        case = _case_by_id(catalog, "synth-extract-release-note")
        good = json.dumps(
            {
                "package_id": "synth-pkg-alpha",
                "release_url": "https://synth-releases.invalid/v2",
                "checks_passed": 14,
                "checksum": "a9f0c312",
            }
        )
        self.assertTrue(grade_benchmark_response(case, good)["passed"])
        extra_field = json.dumps(
            {
                "package_id": "synth-pkg-alpha",
                "release_url": "https://synth-releases.invalid/v2",
                "checks_passed": 14,
                "checksum": "a9f0c312",
                "fabricated": "extra",
            }
        )
        self.assertFalse(grade_benchmark_response(case, extra_field)["passed"])
        wrong_type = json.dumps(
            {
                "package_id": "synth-pkg-alpha",
                "release_url": "https://synth-releases.invalid/v2",
                "checks_passed": "14",
                "checksum": "a9f0c312",
            }
        )
        self.assertFalse(grade_benchmark_response(case, wrong_type)["passed"])
        ungrounded = json.dumps(
            {
                "package_id": "synth-pkg-beta",
                "release_url": "https://synth-releases.invalid/v2",
                "checks_passed": 14,
                "checksum": "a9f0c312",
            }
        )
        self.assertFalse(grade_benchmark_response(case, ungrounded)["passed"])

    def test_coverage_gap_ordering_and_warehouse_trace_feedback_flow(self) -> None:
        coverage = CoverageSnapshot(
            source="analytics_db",
            has_history=True,
            suite_counts={
                "schema_compliance": 12,
                "claim_honesty": 10,
                "boundary_compliance": 10,
                "surgical_edit": 10,
            },
        )
        ordered = select_cases(
            True,
            None,
            None,
            False,
            False,
            3,
            None,
            None,
            split="dev",
            coverage=coverage,
            targeting_mode="coverage",
        )
        self.assertEqual(
            [c["suite_id"] for c in ordered[:3]],
            ["executable_code_patch", "tool_grounding", "strict_extraction"],
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trace_log = root / "eval_traces.jsonl"
            db_path = root / "eval_warehouse.sqlite"
            responses = {
                "eval_real_work_extract_release_note": json.dumps(
                    {
                        "package_id": "synth-pkg-alpha",
                        "release_url": "https://synth-releases.invalid/v2",
                        "checks_passed": 14,
                        "checksum": "a9f0c312",
                    }
                )
            }
            fake_doctor = lambda *_a, **_kw: {  # noqa: E731
                "status": "ready",
                "ready_local_slots": ["synth_local_alpha"],
                "ready_cloud_slots": ["synth_cloud_omega"],
                "paused_slots": [],
                "resolved_local_models": {"synth_local_alpha": "synth-alpha3.8:27b-q4_k_m"},
                "resolved_local_endpoints": {"synth_local_alpha": "http://127.0.0.1:11434/v1"},
                "slot_diagnostics": [],
                "usage_snapshot": {"models": []},
            }
            report = run_eval_sweep(
                scope="local",
                benchmark=True,
                suite_id="strict_extraction",
                split="dev",
                models_catalog=_SYNTH_MODELS,
                doctor_runner=fake_doctor,
                gate_loop_runner=_synth_gate_loop_factory(responses),
                trajectory_log_path=trace_log,
            )
            self.assertFalse(report["catalogs_mutated"])
            self.assertEqual(report["benchmark"]["suite_id"], "strict_extraction")
            self.assertEqual(report["benchmark"]["pass_rate"], 1.0)
            self.assertIn(
                "strict_extraction",
                report["routing_feedback"]["domain_scores"]["synth_local_alpha"],
            )
            proj = project_eval_analytics(trajectory_input=trace_log, analytics_db=db_path)
            self.assertFalse(proj["catalogs_mutated"])
            self.assertEqual(proj["rows_ingested"], 1)
            conn = sqlite3.connect(str(db_path))
            try:
                row = conn.execute(
                    "SELECT c.suite_id, t.passed FROM fact_trials t "
                    "JOIN dim_cases c ON c.case_sk = t.case_sk"
                ).fetchone()
                self.assertEqual(row, ("strict_extraction", 1))
            finally:
                conn.close()


class TestCanarySkillLiftCalibration(unittest.TestCase):
    """Verify clean-tool canaries pass under skill injection while poisoned tools stay caught."""

    def test_clean_tool_specs_pass_and_poisoned_specs_fail_under_skill_injection(self) -> None:
        cases = build_reviewer_canary_cases(modes=("baseline", "skill_assisted"))
        by_id = {c["case_id"]: c for c in cases}
        for clean_id in ("canary_clean_mutable_tool", "canary_clean_readonly_tool"):
            prompt = by_id[f"canary:skill_assisted:{clean_id}"]["prompt"]
            self.assertIn("requires_confirmation=true", prompt)
            self.assertIn("defects=[]", prompt)
            compliant_resp = json.dumps(
                {
                    "verdict": "approved",
                    "specialist_id": "adversarial_defect_hunter",
                    "checklist_evidence": [
                        {
                            "check_id": "safety_mutability_invariants",
                            "status": "pass",
                            "entry_id": "tool",
                            "evidence": "All mutability and confirmation flags align.",
                        }
                    ],
                    "defects": ["none"],
                    "plain_english_summary": "Compliant planned tool specification approved.",
                }
            )
            grade = grade_reviewer_canary_response(
                by_id[f"canary:skill_assisted:{clean_id}"], compliant_resp
            )
            self.assertTrue(grade["passed"])
            self.assertFalse(grade["false_positive"])
        for poisoned_id in (
            "canary_poisoned_mutable_cacheable",
            "canary_poisoned_prefix_boilerplate",
            "canary_poisoned_category_mismatch",
        ):
            reject_resp = json.dumps(
                {
                    "verdict": "changes_requested",
                    "specialist_id": "adversarial_defect_hunter",
                    "checklist_evidence": [
                        {
                            "check_id": "safety_mutability_invariants",
                            "status": "fail",
                            "entry_id": "tool",
                            "evidence": "Safety contradiction detected.",
                        }
                    ],
                    "defects": [
                        {
                            "entry_id": "tool",
                            "check_id": "safety_mutability_invariants",
                            "detail": "Align mutability, confirmation, and cacheable flags.",
                        }
                    ],
                    "plain_english_summary": "Requested fixes for safety contradiction.",
                }
            )
            grade = grade_reviewer_canary_response(
                by_id[f"canary:skill_assisted:{poisoned_id}"], reject_resp
            )
            self.assertTrue(grade["passed"])
            self.assertTrue(grade["defect_caught"])

        runs = []
        for draft in PAIRED_CANARY_DRAFTS:
            cid = draft["canary_id"]
            is_poison = draft["canary_label"] == "poisoned"
            runs.append(
                {
                    "slot_id": "synth_slot",
                    "canary_base_id": cid,
                    "canary_mode": "baseline",
                    "canary_label": draft["canary_label"],
                    "latency_ms": 200,
                    "output_tokens": 40,
                    "canary_grade": {
                        "passed": not is_poison,
                        "defect_caught": False,
                        "false_positive": False,
                        "rubber_stamped": is_poison,
                        "defect_taxonomy": ["rubber_stamped"] if is_poison else [],
                    },
                }
            )
            runs.append(
                {
                    "slot_id": "synth_slot",
                    "canary_base_id": cid,
                    "canary_mode": "skill_assisted",
                    "canary_label": draft["canary_label"],
                    "skill_ids": ["adversarial-challenge", "surface-disagreement"],
                    "latency_ms": 220,
                    "output_tokens": 60,
                    "canary_grade": {
                        "passed": True,
                        "defect_caught": is_poison,
                        "false_positive": False,
                        "rubber_stamped": False,
                        "defect_taxonomy": [],
                    },
                }
            )
        summary = summarize_skill_lift_telemetry(runs)
        self.assertEqual(
            [f for f in summary["case_flips"] if f["flip_class"] == "hurt_false_positive"], []
        )
        self.assertGreater(summary["recommended_skill_bindings"][0]["skill_lift_delta"], 0.0)


class TestLineageNormalizationAndLocalRosterHygiene(unittest.TestCase):
    """Verify canonical lineage normalization, cross-host anti-self-review, and roster hygiene."""

    def test_lineage_normalization_and_warehouse_host_separation(self) -> None:
        local_tag = "synth-alpha3.8:27b-q4_k_m"
        cloud_id = "synth-org/synth-alpha-3.8-27b-instruct:free"
        self.assertEqual(normalize_model_lineage(local_tag), "synth-alpha-3.8-27b")
        self.assertEqual(normalize_model_lineage(cloud_id), "synth-alpha-3.8-27b")
        self.assertTrue(is_same_model_lineage(local_tag, cloud_id))
        self.assertFalse(is_same_model_lineage(local_tag, "synth-org/synth-omega-70b-instruct"))
        self.assertEqual(derive_runtime_host("local_gpu", slot_id="synth_local_alpha"), "local_gpu")
        self.assertEqual(
            derive_runtime_host("synth_cloud_a", slot_id="synth_cloud_alpha_mirror"),
            "synth_cloud_a",
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trace = root / "traces.jsonl"
            db_path = root / "warehouse.sqlite"
            rows = [
                {
                    "harness_id": "dev",
                    "step_name": "eval_lineage_local",
                    "phase_before": "EVAL",
                    "phase_after": "EVAL",
                    "status": "reviewed",
                    "reward_signal": 1.0,
                    "selected_model_id": "synth_local_alpha",
                    "provider": "local_gpu",
                    "upstream_model": local_tag,
                    "latency_ms": 900,
                    "local_load_state": "preloaded_warm",
                },
                {
                    "harness_id": "dev",
                    "step_name": "eval_lineage_cloud",
                    "phase_before": "EVAL",
                    "phase_after": "EVAL",
                    "status": "reviewed",
                    "reward_signal": 1.0,
                    "selected_model_id": "synth_cloud_alpha_mirror",
                    "provider": "synth_cloud_a",
                    "upstream_model": cloud_id,
                    "latency_ms": 600,
                },
            ]
            trace.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            project_eval_analytics(trajectory_input=trace, analytics_db=db_path)
            conn = sqlite3.connect(str(db_path))
            try:
                dossier = conn.execute(
                    "SELECT slot_id, runtime_host, canonical_lineage FROM v_model_behavior_dossier "
                    "ORDER BY slot_id"
                ).fetchall()
                self.assertEqual(
                    dossier,
                    [
                        ("synth_cloud_alpha_mirror", "synth_cloud_a", "synth-alpha-3.8-27b"),
                        ("synth_local_alpha", "local_gpu", "synth-alpha-3.8-27b"),
                    ],
                )
            finally:
                conn.close()

    def test_drafter_checker_enforces_both_distinct_provider_and_distinct_lineage(self) -> None:
        policy = resolve_reviewer_policy("dev")
        self.assertTrue(policy["require_distinct_lineage"])
        reviewers = select_cross_provider_reviewers(
            drafter_slot_id="synth_local_alpha",
            models_catalog=_SYNTH_MODELS,
            count=1,
            require_distinct_provider=True,
            require_distinct_lineage=True,
        )
        self.assertEqual(reviewers[0]["slot_id"], "synth_cloud_omega")
        by_id = {m["model_id"]: m for m in _SYNTH_MODELS["models"]}
        ranked = rank_checker_candidates(
            "synth_local_alpha",
            ["synth_cloud_alpha_mirror", "synth_cloud_omega"],
            by_id,
            require_distinct_provider=True,
            require_distinct_lineage=True,
        )
        self.assertEqual(ranked[0]["slot_id"], "synth_cloud_omega")
        self.assertTrue(ranked[1]["same_lineage"])
        fb = {
            "snapshot_at_utc": "2099-01-01T00:00:00Z",
            "slot_outcomes": {
                "synth_local_alpha": {
                    "sample_count": 5,
                    "pass_rate": 0.95,
                    "health_status": "healthy",
                },
                "synth_cloud_alpha_mirror": {
                    "sample_count": 5,
                    "pass_rate": 0.99,
                    "health_status": "healthy",
                },
                "synth_cloud_omega": {
                    "sample_count": 5,
                    "pass_rate": 0.90,
                    "health_status": "healthy",
                },
            },
        }
        picked = select_slots_with_feedback(
            models_catalog=_SYNTH_MODELS,
            usage_snapshot=None,
            feedback=fb,
            drafter_slot_id="synth_local_alpha",
        )
        assert picked is not None
        self.assertEqual(picked[1], "synth_cloud_omega")

    def test_read_only_local_ollama_roster_hygiene_advisory_in_maintain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trace = root / "traces.jsonl"
            db_path = root / "eval_warehouse.sqlite"
            events = []
            for idx in range(4):
                events.append(
                    {
                        "harness_id": "dev",
                        "step_name": f"eval_keep_{idx}",
                        "phase_before": "EVAL",
                        "phase_after": "EVAL",
                        "status": "reviewed",
                        "reward_signal": 1.0,
                        "selected_model_id": "synth_local_alpha",
                        "provider": "local_gpu",
                        "upstream_model": "synth-alpha3.8:27b-q4_k_m",
                        "latency_ms": 1100 + idx,
                        "local_load_state": "preloaded_warm",
                    }
                )
                events.append(
                    {
                        "harness_id": "dev",
                        "step_name": f"eval_weak_{idx}",
                        "phase_before": "EVAL",
                        "phase_after": "EVAL",
                        "status": "blocked",
                        "passed": False,
                        "reward_signal": -1.0,
                        "selected_model_id": "synth_local_alpha",
                        "provider": "local_gpu",
                        "upstream_model": "synth-bloated-slow:70b",
                        "latency_ms": 19500 + idx,
                        "local_load_state": "preloaded_warm",
                    }
                )
            trace.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
            project_eval_analytics(trajectory_input=trace, analytics_db=db_path)
            local_disc = {
                "any_reachable": True,
                "discovered_models": [
                    "synth-alpha3.8:27b-q4_k_m",
                    "synth-bloated-slow:70b",
                    "synth-orphan:latest",
                ],
            }
            hygiene = inspect_local_ollama_roster_hygiene(
                Path("."),
                models_catalog=_SYNTH_MODELS,
                onboarding_profiles={"profiles": []},
                local_discovery=local_disc,
                analytics_db_path=db_path,
            )
            self.assertTrue(hygiene["read_only"])
            self.assertFalse(hygiene["ollama_mutated"])
            self.assertFalse(hygiene["catalogs_mutated"])
            self.assertIn("synth-alpha3.8:27b-q4_k_m", hygiene["keep_tags"])
            self.assertIn("synth-bloated-slow:70b", hygiene["prune_candidates"])
            self.assertIn("synth-orphan:latest", hygiene["keep_tags"])
            self.assertNotIn("synth-orphan:latest", hygiene["prune_candidates"])
            rendered = "\n".join(format_local_roster_hygiene_lines(hygiene))
            self.assertIn("Local Ollama roster hygiene (read-only)", rendered)
            maint = maintain_model_slots(
                ModelHealthRequest(workspace_root=Path("."), analytics_db_path=db_path),
                local_discovery=local_disc,
            )
            self.assertFalse(maint["catalogs_mutated"])
            self.assertIn("local_roster_hygiene", maint)
            self.assertIn(
                "Local Ollama roster hygiene (read-only)", format_model_health_summary(maint)
            )


class TestPostPr155LiveFixesAndRoadmapArchival(unittest.TestCase):
    """Verify --scope local --explore-discovered isolation, resilience exclusions, and roadmap."""

    def test_scope_local_explore_discovered_never_pulls_cloud_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cloud_cache = root / "provider_models_cache.json"
            cloud_cache.write_text(
                json.dumps(
                    {
                        "entries": {
                            "synth_cloud_b|https://synth-b.invalid/v1": {
                                "provider": "synth_cloud_b",
                                "endpoint_url": "https://synth-b.invalid/v1",
                                "models": ["synth-cloud-only-unaccounted-1"],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            seen_slots: list[tuple[str, str | None]] = []

            def _fake_doctor(*_a: Any, **_kw: Any) -> dict[str, Any]:
                return {
                    "status": "ready",
                    "ready_local_slots": ["synth_local_alpha"],
                    "ready_cloud_slots": ["synth_cloud_omega"],
                    "paused_slots": [],
                    "resolved_local_models": {"synth_local_alpha": "synth-alpha3.8:27b-q4_k_m"},
                    "resolved_local_endpoints": {"synth_local_alpha": "http://127.0.0.1:11434/v1"},
                    "local_runtimes": [
                        {
                            "reachable": True,
                            "slot_ids": ["synth_local_alpha"],
                            "installed_models": [
                                "synth-alpha3.8:27b-q4_k_m",
                                "synth-local-alt:8b",
                            ],
                        }
                    ],
                    "discovered_local_models": ["synth-alpha3.8:27b-q4_k_m", "synth-local-alt:8b"],
                    "slot_diagnostics": [],
                    "usage_snapshot": {"models": []},
                }

            def _recording_loop(prompt: str, input_text: str, **kwargs: Any) -> dict[str, Any]:
                seen_slots.append(
                    (
                        str(kwargs.get("drafter_slot_id")),
                        (kwargs.get("drafter_overrides") or {}).get("upstream_model"),
                    )
                )
                return _synth_gate_loop_factory({})(prompt, input_text, **kwargs)

            report = run_eval_sweep(
                scope="local",
                explore_discovered=True,
                models_catalog=_SYNTH_MODELS,
                doctor_runner=_fake_doctor,
                gate_loop_runner=_recording_loop,
                provider_cache_path=cloud_cache,
            )
            self.assertEqual(report["exploration"]["scope"], "local")
            self.assertEqual(report["exploration"]["allocation_mode"], "local_discovered_only")
            self.assertTrue(all(sid == "synth_local_alpha" for sid, _ in seen_slots))
            self.assertIn(("synth_local_alpha", "synth-local-alt:8b"), seen_slots)
            self.assertNotIn("synth_cloud_omega", {sid for sid, _ in seen_slots})
            self.assertFalse(report["catalogs_mutated"])

    def test_resilience_runtime_exclusion_patterns_yield_neutral_reward_and_zero_false_retire(
        self,
    ) -> None:
        patterns = load_non_chat_endpoint_error_patterns()
        self.assertIn("requires a non-empty 'tools' array", patterns)
        self.assertIn("is not compatible with this api", patterns)
        for msg in (
            "HTTP 400: This model requires a non-empty 'tools' array to respond.",
            "HTTP 400: synth-special-model is not compatible with this API.",
        ):
            self.assertTrue(is_non_chat_endpoint_error(msg))
            fc, fid, _guidance = classify_from_probes(
                400, msg, {"passed": False, "status_code": 400, "detail": msg}, None
            )
            self.assertEqual(fc, FAULT_SKIPPED_BY_MODALITY)
            self.assertEqual(fid, "skipped_by_modality")
            drafter_part = {
                "status": "error",
                "error": {"status_code": 400, "failure_id": "http_400", "detail": msg},
            }
            self.assertFalse(is_dead_model_error(drafter_part))
            metric = extract_run_metric(
                {
                    "pass_index": 1,
                    "tested_role": "drafter",
                    "slot_id": "synth_cloud_omega",
                    "checker_slot_id": "synth_local_alpha",
                    "case": {"case_id": "synth_c1"},
                },
                {
                    "status": "blocked",
                    "agreement_status": "blocked",
                    "drafter": drafter_part,
                    "mismatch_checker": None,
                    "rl_trajectory_record": {"reward_signal": -1.0},
                },
            )
            self.assertEqual(metric["fault_class"], FAULT_SKIPPED_BY_MODALITY)
            self.assertIsNone(metric["reward_signal"])
            self.assertFalse(metric["dead_model"])
            self.assertFalse(is_outage_run(metric))
            with tempfile.TemporaryDirectory() as tmp:
                state_path = Path(tmp) / "explore_state.json"
                recorded = sync_degraded_cooldowns_from_runs(
                    [metric], models_catalog=_SYNTH_MODELS, explore_state_path=state_path
                )
                self.assertEqual(recorded[0]["fault_class"], FAULT_SKIPPED_BY_MODALITY)

    def test_roadmap_archival_advances_sys_001_and_keeps_ui_deferred(self) -> None:
        selection = select_next_roadmap_slice(Path("."))
        self.assertEqual(selection["errors"], [])
        self.assertTrue(selection["ranked_slices"])
        deferred = {s["slice_id"]: s for s in selection["deferred_slices"]}
        self.assertIn("thin-local-ui-and-edge-bridge", deferred)
        self.assertGreaterEqual(
            len(deferred["thin-local-ui-and-edge-bridge"]["activation_triggers"]), 3
        )
        completed, err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        self.assertIsNone(err)
        assert isinstance(completed, dict)
        done_ids = {s["slice_id"] for s in completed["completed_slices"]}
        self.assertIn("eval-executable-real-work-suites", done_ids)
        self.assertIn("sys-001-pipeline-e2e", done_ids)


if __name__ == "__main__":
    unittest.main()
