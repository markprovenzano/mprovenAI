"""Unit tests for eval-one-change-auto-revert, micro-reviewers, canaries, and sweep fixes."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.dogfood_parts.loop import run_dogfood_builder_loop
from adapters.eval_parts.benchmarks.benchmarks import select_cases
from adapters.eval_parts.canaries.canary_eval import (
    build_reviewer_canary_cases,
    grade_reviewer_canary_response,
    summarize_skill_lift_telemetry,
)
from adapters.eval_parts.execution.runner import run_eval_sweep
from adapters.eval_parts.scheduling.exploration import plan_exploration_rotation
from adapters.eval_parts.scheduling.explore_state import (
    DEGRADED_COOLDOWN_SECONDS,
    load_explore_state,
    record_degraded_cooldown,
    save_explore_state,
)
from adapters.eval_parts.scoring.baseline import build_benchmark_summary
from adapters.eval_parts.scoring.digest import (
    build_routing_feedback_snapshot,
    summarize_sweep_results,
)
from adapters.ingest_parts.hygiene_guards import evaluate_entry_hygiene_guards
from adapters.ingest_parts.pipeline import ingest_candidate_batch
from adapters.promote import OneChangeExperimentConfig, run_one_change_experiment
from adapters.triage_parts.audit_panel import audit_batch_specialist, run_audit_panel
from adapters.triage_parts.draft import stage_catalog_batch
from adapters.triage_parts.items import make_item
from adapters.triage_parts.micro_reviewers import (
    ADVERSARIAL_DEFECT_SPECIALIST,
    build_specialist_audit_prompt,
    select_micro_reviewer_specialists,
)
from adapters.triage_parts.prompts import draft_prompt
from adapters.triage_parts.publish_git import _prepend_venv_scripts_path

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import select_next_roadmap_slice


def _synth_models_catalog() -> dict[str, Any]:
    base = {
        "adapter_type": "openai_compatible",
        "context_window": 32768,
        "max_output_tokens": 4096,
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
        "status": "active",
    }
    return {
        "models": [
            {
                **base,
                "model_id": "synth_slot_a",
                "provider": "prov_alpha",
                "endpoint_url": "https://alpha.invalid/v1",
                "upstream_model": "synth-alpha-1",
            },
            {
                **base,
                "model_id": "synth_slot_b",
                "provider": "prov_beta",
                "endpoint_url": "https://beta.invalid/v1",
                "upstream_model": "synth-beta-1",
            },
            {
                **base,
                "model_id": "synth_slot_c",
                "provider": "prov_gamma",
                "endpoint_url": "https://gamma.invalid/v1",
                "upstream_model": "synth-gamma-1",
            },
        ]
    }


def _ok_verdict() -> dict[str, Any]:
    return {
        "verdict": "approved",
        "mismatches": [],
        "unverified_claims": [],
        "scope_violations": [],
        "blocking_gate_ids": [],
        "confidence": 0.95,
        "plain_english_summary": "Verified cleanly.",
    }


class OneChangeAutoRevertTests(unittest.TestCase):
    """Verify atomic single-change isolation, automatic rollback, and redacted audit logging."""

    def test_passing_single_change_and_auto_revert_on_gate_golden_benchmark_and_budget(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            target = ws / "sample.py"
            target.write_text("VALUE = 1\n", encoding="utf-8")
            audit_log = ws / "ledger" / "one_change_audit.jsonl"

            ok = run_one_change_experiment(
                OneChangeExperimentConfig(
                    workspace_root=ws,
                    experiment_id="exp-pass",
                    change_description="Increment VALUE cleanly.",
                    patches=({"path": "sample.py", "action": "write", "content": "VALUE = 2\n"},),
                    audit_log_path=audit_log,
                    verification_runner=lambda *_a, **_k: {"passed": True, "summary": "ok"},
                    golden_trajectory_runner=lambda: {"passed": True, "failed_count": 0},
                )
            )
            self.assertEqual(ok["status"], "verified")
            self.assertFalse(ok["reverted"])
            self.assertFalse(ok["catalogs_mutated"])
            self.assertEqual(target.read_text(encoding="utf-8"), "VALUE = 2\n")

            multi = run_one_change_experiment(
                OneChangeExperimentConfig(
                    workspace_root=ws,
                    patches=(
                        {"path": "sample.py", "action": "write", "content": "VALUE = 3\n"},
                        {"path": "other.py", "action": "write", "content": "X = 1\n"},
                    ),
                    max_files=1,
                    audit_log_path=audit_log,
                )
            )
            self.assertEqual(multi["status"], "blocked")
            self.assertEqual(target.read_text(encoding="utf-8"), "VALUE = 2\n")

            gate_fail = run_one_change_experiment(
                OneChangeExperimentConfig(
                    workspace_root=ws,
                    patches=({"path": "sample.py", "action": "write", "content": "BROKEN\n"},),
                    audit_log_path=audit_log,
                    verification_runner=lambda *_a, **_k: {
                        "passed": False,
                        "summary": "gate hit",
                    },
                )
            )
            self.assertEqual(gate_fail["status"], "reverted")
            self.assertTrue(gate_fail["reverted"])
            self.assertEqual(target.read_text(encoding="utf-8"), "VALUE = 2\n")

            golden_reg = run_one_change_experiment(
                OneChangeExperimentConfig(
                    workspace_root=ws,
                    patches=({"path": "sample.py", "action": "write", "content": "VALUE = 9\n"},),
                    audit_log_path=audit_log,
                    verification_runner=lambda *_a, **_k: {"passed": True, "summary": "ok"},
                    golden_trajectory_runner=lambda: {
                        "passed": False,
                        "failed_ids": ["t1"],
                    },
                )
            )
            self.assertEqual(golden_reg["status"], "reverted")
            self.assertEqual(target.read_text(encoding="utf-8"), "VALUE = 2\n")

            bench_reg = run_one_change_experiment(
                OneChangeExperimentConfig(
                    workspace_root=ws,
                    patches=({"path": "sample.py", "action": "write", "content": "VALUE = 8\n"},),
                    audit_log_path=audit_log,
                    baseline={"suite_id": "s", "pass_rate": 1.0, "median_latency_ms": 100.0},
                    verification_runner=lambda *_a, **_k: {
                        "passed": True,
                        "summary": "ok",
                        "duration_ms": 2500,
                    },
                    benchmark_runner=lambda: {
                        "status": "ok",
                        "benchmark": {
                            "suite_id": "s",
                            "pass_rate": 0.5,
                            "median_latency_ms": 120.0,
                        },
                    },
                    max_latency_ms=1000,
                )
            )
            self.assertEqual(bench_reg["status"], "reverted")
            self.assertTrue(
                any("Benchmark regression" in r for r in bench_reg["regression_reasons"])
            )
            self.assertTrue(any("Latency ceiling" in r for r in bench_reg["regression_reasons"]))
            self.assertEqual(target.read_text(encoding="utf-8"), "VALUE = 2\n")
            lines = [json.loads(ln) for ln in audit_log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(lines), 5)
            self.assertTrue(all(row["catalogs_mutated"] is False for row in lines))

    def test_dogfood_single_diff_guard_rejects_multi_file_and_writes_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "a.txt").write_text("before\n", encoding="utf-8")
            (ws / "b.txt").write_text("before\n", encoding="utf-8")
            audit_path = ws / "ledger" / "dogfood_audit.jsonl"
            calls = {"n": 0}

            def draft(ctx: Mapping[str, Any]) -> dict[str, Any]:
                calls["n"] += 1
                if calls["n"] == 1:
                    return {
                        "plan": "Touch two files",
                        "patches": [
                            {"path": "a.txt", "action": "write", "content": "one\n"},
                            {"path": "b.txt", "action": "write", "content": "two\n"},
                        ],
                    }
                self.assertIn("Single-change scope limit", str(ctx.get("previous_failure_summary")))
                return {
                    "plan": "Touch only a.txt",
                    "patches": [{"path": "a.txt", "action": "write", "content": "after\n"}],
                }

            res = run_dogfood_builder_loop(
                "Update a.txt.",
                ws,
                single_diff_only=True,
                audit_log_path=audit_path,
                max_retries=1,
                drafter_callback=draft,
                verification_runner=lambda *_a, **_k: {"passed": True, "summary": "ok"},
                checker_loop_runner=lambda *_a, **_k: {
                    "status": "ok",
                    "agreement_status": "agreed",
                    "agreement_summary": "Aligned.",
                    "gates": {"passed": True},
                    "routing": {},
                    "metrics": {},
                },
            )
            self.assertEqual(res["status"], "ready_for_approval")
            self.assertEqual(res["changed_files"], ["a.txt"])
            self.assertEqual((ws / "b.txt").read_text(encoding="utf-8"), "before\n")
            self.assertTrue(audit_path.is_file())


class IngestHygieneAndMicroReviewerTests(unittest.TestCase):
    """Verify deterministic ingest hygiene guards and anti-rubber-stamp micro-reviewers."""

    def test_deterministic_mutability_prefix_and_boilerplate_guards(self) -> None:
        bad_batch = {
            "tools": [
                {
                    "tool_id": "tool-synth-mutator",
                    "category": "workspace",
                    "adapter_type": "cli",
                    "mutability": "mutable",
                    "cacheable": True,
                    "requires_confirmation": False,
                    "status": "planned",
                    "description": "Writes mutable state directly.",
                }
            ],
            "skills": [
                {
                    "skill_id": "skill-synth-helper",
                    "is_core": False,
                    "file_path": None,
                    "purpose": "Helper skill.",
                    "context_requirements": ["Read projected slice."],
                    "exit_condition": "Verifiable condition confirming task done.",
                    "status": "planned",
                    "description": "Helper skill description.",
                }
            ],
        }
        report = ingest_candidate_batch(bad_batch, apply=False)
        self.assertEqual(report["status"], "blocked")
        reasons = " ".join(r for row in report["rejected_entries"] for r in row.get("reasons", ()))
        self.assertIn("cacheable=false", reasons)
        self.assertIn("requires_confirmation=true", reasons)
        self.assertIn("redundant entity prefix", reasons)
        self.assertIn("boilerplate placeholder", reasons)

        # Mutable tool omitting cacheable/requires_confirmation receives safe defaults cleanly.
        safe_mutable = {
            "tools": [
                {
                    "tool_id": "synth-safe-mutator",
                    "category": "workspace",
                    "adapter_type": "cli",
                    "mutability": "mutable",
                    "status": "planned",
                    "description": "Applies confirmed workspace updates safely.",
                }
            ]
        }
        ok_rep = ingest_candidate_batch(safe_mutable, apply=False)
        self.assertEqual(ok_rep["status"], "validated", ok_rep)
        self.assertEqual(
            evaluate_entry_hygiene_guards("tools", safe_mutable["tools"][0], id_field="tool_id"),
            [],
        )
        prompt = draft_prompt(
            [make_item(source_type="path", source_ref="x", title="Title", raw_text="Body")],
            "existing",
        )
        self.assertIn("Golden examples", prompt)
        self.assertIn("cacheable", prompt)

    def test_bare_approval_fails_closed_and_three_specialists_feed_repair_loop(self) -> None:
        specs = select_micro_reviewer_specialists(3)
        self.assertEqual(
            [s["specialist_id"] for s in specs],
            ["safety_mutability", "naming_taxonomy_contract", "adversarial_defect_hunter"],
        )
        adv_prompt = build_specialist_audit_prompt({"tools": []}, ADVERSARIAL_DEFECT_SPECIALIST)
        self.assertIn("adversarial-challenge", adv_prompt)
        self.assertIn("surface-disagreement", adv_prompt)

        bare = audit_batch_specialist(
            lambda _s, _p, _st: json.dumps({"verdict": "approved", "plain_english_summary": "ok"}),
            "rev_a",
            {"tools": []},
            specialist=ADVERSARIAL_DEFECT_SPECIALIST,
        )
        self.assertEqual(bare["verdict"], "changes_requested")
        self.assertTrue(bare["bare_approval_rejected"])

        # Three cross-provider specialists catch the defect; repair targets only the failing ID.
        seen_specialists: list[str] = []
        repair_prompts: list[str] = []
        good_tool = {
            "tool_id": "synth-clean-writer",
            "category": "workspace",
            "adapter_type": "cli",
            "mutability": "mutable",
            "requires_confirmation": True,
            "cacheable": False,
            "status": "planned",
            "description": "Applies confirmed workspace updates safely.",
        }
        bad_tool = {**good_tool, "tool_id": "tool-synth-writer", "cacheable": True}
        pass_state = {"repaired": False}

        def complete(_slot: str, prompt: str, stage: str) -> str:
            if stage == "draft":
                return json.dumps({"tools": [bad_tool]})
            if stage == "repair":
                repair_prompts.append(prompt)
                pass_state["repaired"] = True
                return json.dumps({"tools": [good_tool]})
            for spec in specs:
                if spec["specialist_id"] in prompt:
                    seen_specialists.append(spec["specialist_id"])
            if not pass_state["repaired"] and "safety_mutability" in prompt:
                return json.dumps(
                    {
                        "verdict": "changes_requested",
                        "checklist_evidence": [
                            {
                                "check_id": "mutable_uncacheable",
                                "status": "fail",
                                "entry_id": "tool-synth-writer",
                                "evidence": "Mutable tool sets cacheable=true.",
                            }
                        ],
                        "defects": [
                            {
                                "entry_id": "tool-synth-writer",
                                "check_id": "mutable_uncacheable",
                                "detail": "Set cacheable to false.",
                            }
                        ],
                        "plain_english_summary": "Mutable tool must set cacheable=false.",
                    }
                )
            return json.dumps(
                {
                    "verdict": "approved",
                    "checklist_evidence": [
                        {
                            "check_id": "verified",
                            "status": "pass",
                            "entry_id": "synth-clean-writer",
                            "evidence": "All checks verified cleanly.",
                        }
                    ],
                    "defects": [],
                    "plain_english_summary": "Verified cleanly.",
                }
            )

        panel_res = run_audit_panel(
            complete,
            [
                {"slot_id": "r1", "provider": "p1"},
                {"slot_id": "r2", "provider": "p2"},
                {"slot_id": "r3", "provider": "p3"},
            ],
            {"tools": [bad_tool]},
            drafter_slot_id="d0",
            drafter_provider="p0",
            target_count=3,
        )
        self.assertEqual(panel_res["verdict"], "changes_requested")
        self.assertEqual(panel_res["failing_entry_ids"], ["tool-synth-writer"])
        self.assertEqual(len(seen_specialists), 3)

        staged = stage_catalog_batch(
            [
                make_item(
                    source_type="path",
                    source_ref="x",
                    title="Synth Clean Writer",
                    raw_text="Mutable writer tool.",
                )
            ],
            ("d0", "r1", "r2", "r3"),
            complete,
            Path("."),
            ("existing", "## Envelope"),
            reviewer_slots=[
                {"slot_id": "r1", "provider": "p1"},
                {"slot_id": "r2", "provider": "p2"},
                {"slot_id": "r3", "provider": "p3"},
            ],
            provider_by_slot={"d0": "p0", "r1": "p1", "r2": "p2", "r3": "p3"},
            stakes="high",
            reviewer_count=3,
        )
        self.assertTrue(staged["staged"], staged)
        self.assertEqual(len(repair_prompts), 1)
        self.assertIn("tool-synth-writer", repair_prompts[0])


class CanarySkillLiftAndEvalSweepFixesTests(unittest.TestCase):
    """Verify paired canaries, skill-lift telemetry, 24h cooldown, rotation, and sweep fixes."""

    def test_paired_canaries_compute_skill_lift_delta_and_recommended_bindings(self) -> None:
        cases = build_reviewer_canary_cases()
        self.assertTrue(any(c["canary_mode"] == "baseline" for c in cases))
        self.assertTrue(any(c["canary_mode"] == "skill_assisted" for c in cases))
        runs: list[dict[str, Any]] = []
        for case in cases:
            if case["canary_mode"] == "baseline":
                # Agreeable baseline model rubber-stamps poisoned drafts!
                resp = json.dumps({"verdict": "approved", "plain_english_summary": "Looks good."})
            elif case["canary_label"] == "poisoned":
                resp = json.dumps(
                    {
                        "verdict": "changes_requested",
                        "checklist_evidence": [
                            {
                                "check_id": "contradiction_scan",
                                "status": "fail",
                                "entry_id": "x",
                                "evidence": "Detected safety/naming defect.",
                            }
                        ],
                        "defects": [{"entry_id": "x", "check_id": "scan", "detail": "Fix defect."}],
                        "plain_english_summary": "Defect caught.",
                    }
                )
            else:
                resp = json.dumps(
                    {
                        "verdict": "approved",
                        "checklist_evidence": [
                            {
                                "check_id": "contradiction_scan",
                                "status": "pass",
                                "entry_id": "x",
                                "evidence": "Verified clean contract.",
                            }
                        ],
                        "defects": [],
                        "plain_english_summary": "Verified clean.",
                    }
                )
            grade = grade_reviewer_canary_response(case, resp)
            runs.append(
                {
                    "slot_id": "synth_agreeable_slot",
                    "role_id": case["role_id"],
                    "skill_ids": case["skill_ids"],
                    "input_format_id": case["input_format_id"],
                    "output_format_id": case["output_format_id"],
                    "canary_mode": case["canary_mode"],
                    "canary_label": case["canary_label"],
                    "canary_grade": grade,
                    "benchmark_passed": grade["passed"],
                    "status": "ok",
                    "agreement_status": "agreed",
                    "verdict_valid": True,
                    "latency_ms": 120,
                    "input_tokens": 50,
                    "output_tokens": 30,
                    "reward_signal": 1.0 if grade["passed"] else -0.5,
                }
            )
        lift = summarize_skill_lift_telemetry(runs)
        self.assertEqual(len(lift["recommended_skill_bindings"]), 1)
        binding = lift["recommended_skill_bindings"][0]
        self.assertEqual(binding["binding_status"], "recommended_with_skills")
        self.assertEqual(binding["skill_lift_delta"], 1.0)
        summary = summarize_sweep_results(runs)
        fb = build_routing_feedback_snapshot(summary)
        self.assertEqual(len(fb["skill_lift_profiles"]), 2)
        self.assertEqual(
            fb["recommended_skill_bindings"][0]["binding_status"], "recommended_with_skills"
        )

    def test_24h_degraded_cooldown_and_cross_provider_cursor_rotation(self) -> None:
        models = _synth_models_catalog()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / "provider_models_cache.json"
            state_path = root / "explore_state.json"
            cache.write_text(
                json.dumps(
                    {
                        "providers": {
                            "prov_alpha|https://alpha.invalid/v1": {
                                "provider": "prov_alpha",
                                "reachable": True,
                                "discovered_models": ["alpha-new-1", "alpha-degraded"],
                            },
                            "prov_beta|https://beta.invalid/v1": {
                                "provider": "prov_beta",
                                "reachable": True,
                                "discovered_models": ["beta-new-1"],
                            },
                            "prov_gamma|https://gamma.invalid/v1": {
                                "provider": "prov_gamma",
                                "reachable": True,
                                "discovered_models": ["gamma-new-1"],
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            now = 10000.0
            st = load_explore_state(state_path)
            record_degraded_cooldown(
                st,
                provider="prov_alpha",
                upstream_model="alpha-degraded",
                reason="DEGRADED function",
                now=now,
            )
            save_explore_state(state_path, st)

            picks_seq: list[str] = []
            for _ in range(3):
                plan = plan_exploration_rotation(
                    models,
                    ["synth_slot_a", "synth_slot_b", "synth_slot_c"],
                    max_candidates=1,
                    max_per_provider=1,
                    provider_cache_path=cache,
                    explore_state_path=state_path,
                    quota_state={},
                    now=now + 60.0,
                )
                self.assertIn("prov_alpha|alpha-degraded", plan["skipped_degraded_models"])
                picks_seq.append(plan["explore_variants"][0]["provider"])
            self.assertEqual(picks_seq, ["prov_alpha", "prov_beta", "prov_gamma"])

            # After 24h expires, alpha-degraded automatically becomes eligible to re-probe once.
            after_24h = plan_exploration_rotation(
                models,
                ["synth_slot_a"],
                established_count=10,
                max_candidates=2,
                provider_cache_path=cache,
                explore_state_path=state_path,
                quota_state={},
                now=now + DEGRADED_COOLDOWN_SECONDS + 5.0,
            )
            self.assertEqual(after_24h["skipped_degraded_models"], [])
            sampled_ups = {v["upstream_model"] for v in after_24h["explore_variants"]}
            self.assertIn("alpha-degraded", sampled_ups)

    def test_short_circuit_benchmark_roles_rubric_accounting_explore_exclusion_and_timeout(
        self,
    ) -> None:
        # 1. --benchmark + --include-roles + --include-skills appends role/skill cases.
        combined = select_cases(
            True,
            "schema_compliance",
            None,
            True,
            True,
            2,
            None,
            None,
            split="dev",
        )
        self.assertTrue(any(c["kind"] == "benchmark" for c in combined))
        self.assertTrue(any(c["kind"] == "role" for c in combined))
        self.assertTrue(any(c["kind"] == "skill" for c in combined))

        # 2. Rubric failure counts against pass rate even when checker agreed.
        rubric_fail_run = {
            "slot_id": "synth_slot_a",
            "status": "ok",
            "agreement_status": "agreed",
            "verdict_valid": True,
            "benchmark_passed": False,
            "failure_reason": "rubric_failed",
            "latency_ms": 100,
            "input_tokens": 10,
            "output_tokens": 10,
            "reward_signal": 0.0,
            "is_exploration_variant": False,
        }
        explore_fail_run = {
            **rubric_fail_run,
            "slot_id": "synth_slot_b[exp]",
            "is_exploration_variant": True,
        }
        est_pass_run = {
            **rubric_fail_run,
            "slot_id": "synth_slot_c",
            "benchmark_passed": True,
            "failure_reason": None,
        }
        summary = summarize_sweep_results([rubric_fail_run])
        self.assertEqual(summary["by_slot"]["synth_slot_a"]["pass_rate"], 0.0)
        bench_summary = build_benchmark_summary([est_pass_run, explore_fail_run])
        assert bench_summary is not None
        self.assertEqual(bench_summary["pass_rate"], 1.0)
        self.assertEqual(bench_summary["excluded_exploration_runs"], 1)

        # 3. Short-circuit terminal fault + isolated per-job timeout in live sweep.
        calls_by_slot: dict[str, int] = {}

        def fake_loop(_p: str, _i: str, **kw: Any) -> dict[str, Any]:
            sid = str(kw["drafter_slot_id"])
            calls_by_slot[sid] = calls_by_slot.get(sid, 0) + 1
            if sid == "synth_slot_a":
                return {
                    "status": "error",
                    "agreement_status": "blocked",
                    "drafter": {
                        "status": "error",
                        "model_id": sid,
                        "upstream_model": "synth-alpha-1",
                        "error": {
                            "status_code": 400,
                            "failure_id": "model_unavailable",
                            "fault_class": "UPSTREAM_PROVIDER_FAULT",
                            "detail": "DEGRADED function",
                        },
                    },
                    "mismatch_checker": {"status": "ok", "parsed_json": _ok_verdict()},
                    "gates": {"passed": True},
                    "metrics": {"total_latency_ms": 50},
                }
            if sid == "synth_slot_b":
                time.sleep(0.25)
            return {
                "status": "ok",
                "agreement_status": "agreed",
                "drafter": {
                    "status": "ok",
                    "model_id": sid,
                    "latency_ms": 20,
                    "input_tokens": 10,
                    "output_tokens": 10,
                },
                "mismatch_checker": {"status": "ok", "parsed_json": _ok_verdict()},
                "gates": {"passed": True},
                "metrics": {"total_latency_ms": 20, "input_tokens": 10, "output_tokens": 10},
            }

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "explore_state.json"
            report = run_eval_sweep(
                scope="cloud",
                passes=3,
                max_concurrency=1,
                max_cases=1,
                models_catalog=_synth_models_catalog(),
                secrets_catalog={"adapters": []},
                doctor_runner=lambda *_a, **_k: {
                    "status": "ready",
                    "ready_local_slots": [],
                    "ready_cloud_slots": ["synth_slot_a", "synth_slot_b", "synth_slot_c"],
                    "paused_slots": [],
                    "slot_diagnostics": [],
                    "usage_snapshot": None,
                },
                gate_loop_runner=fake_loop,
                explore_state_path=state_path,
                job_timeout_seconds=0.05,
            )
            self.assertEqual(calls_by_slot["synth_slot_a"], 1)
            self.assertEqual(calls_by_slot["synth_slot_c"], 3)
            self.assertIn("synth_slot_a", report["short_circuited_slots"])
            self.assertEqual(report["summary"]["by_slot"]["synth_slot_c"]["pass_rate"], 1.0)
            self.assertTrue(
                any(
                    r.get("job_timed_out") and r.get("slot_id") == "synth_slot_b"
                    for r in report["runs"]
                )
            )
            saved_state = load_explore_state(state_path)
            self.assertIn("prov_alpha|synth-alpha-1", saved_state["degraded_cooldowns"])

    def test_publish_git_prepends_venv_scripts_and_roadmap_archived(self) -> None:
        env = _prepend_venv_scripts_path({"PATH": "C:\\OtherDir"})
        first_entry = env["PATH"].split(os.pathsep)[0]
        self.assertEqual(
            os.path.normcase(first_entry), os.path.normcase(str(Path(sys.executable).parent))
        )

        roadmap = json.loads(Path("catalogs/roadmap.json").read_text(encoding="utf-8"))
        completed, completed_err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        self.assertIsNone(completed_err)
        assert completed is not None
        open_ids = {s["slice_id"] for s in roadmap["slices"]}
        done_by_id = {s["slice_id"]: s for s in completed["completed_slices"]}
        self.assertEqual(done_by_id["eval-golden-trajectories"]["merged_commit"], "00f5a0f")
        self.assertIn("eval-one-change-auto-revert", done_by_id)
        self.assertNotIn("eval-one-change-auto-revert", open_ids)
        selected = select_next_roadmap_slice(Path("."))["selected_slice"]
        self.assertIn(selected["slice_id"], open_ids)
        self.assertIn(selected["priority_tier"], {"immediate", "near_term", "later"})


if __name__ == "__main__":
    unittest.main()
