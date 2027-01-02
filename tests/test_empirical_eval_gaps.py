"""Synthetic unit tests covering the four post-PR #147 empirical eval sweep fixes."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path
from typing import Any

from adapters.budget import CycleBudgetConfig, CycleBudgetTracker
from adapters.eval_parts.canaries.canary_cases import build_reviewer_canary_cases
from adapters.eval_parts.canaries.canary_eval import attach_reviewer_canary_grade
from adapters.eval_parts.canaries.canary_runner import run_reviewer_canary_job
from adapters.eval_parts.cli import build_eval_sweep_arg_parser
from adapters.eval_parts.execution.job_guards import (
    TIMEOUT_SHORT_CIRCUIT_REASON,
    SlotFaultShortCircuit,
    sync_degraded_cooldowns_from_runs,
)
from adapters.eval_parts.execution.jobs import run_scheduled_jobs
from adapters.eval_parts.execution.runner import discover_sweep_slots, run_eval_sweep
from adapters.eval_parts.execution.slow_lane import (
    clamp_role_timeout_override,
    effective_job_timeout_seconds,
    is_slow_lane_slot,
)
from adapters.eval_parts.scheduling.cases import schedule_sweep_jobs
from adapters.eval_parts.scheduling.exploration import plan_exploration_rotation
from adapters.eval_parts.scheduling.explore_state import (
    clear_retired_model_for_recovery,
    load_explore_state,
    save_explore_state,
)
from adapters.eval_parts.scoring.metrics import extract_run_metric
from adapters.model_check_parts.verdict import (
    extract_structured_verdict_json,
    normalize_canary_audit_verdict,
    validate_audit_verdict,
)
from adapters.quota_parts.governor import QuotaGovernor
from adapters.quota_parts.policy import AimdPolicy
from adapters.transport_parts.constants import HttpTransportResponse


def _synth_cloud_slot(model_id: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "model_id": model_id,
        "provider": "synth-prov-alpha",
        "adapter_type": "openai_compatible",
        "endpoint_url": "https://alpha.invalid/v1",
        "upstream_model": "synth-model-a",
        "api_path": "/chat/completions",
        "health_paths": ["/models"],
        "auth_header": None,
        "auth_scheme": None,
        "secret_ref": None,
        "fallback_chain": [],
        "context_window": 32768,
        "max_output_tokens": 2048,
        "supports_structured_outputs": True,
        "supports_tool_calling": True,
        "supports_vision": False,
        "reasoning_effort": "none",
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "latency_p95_ms": 900,
        "tier": "balanced",
        "privacy_tier": "cloud_zero_retention",
        "rpm_limit": 30,
        "tpm_limit": 100000,
        "temperature": 0.0,
        "top_p": 1.0,
        "stop_sequences": [],
        "timeout_seconds": 30,
        "status": "active",
    }
    if "endpoint" in overrides:
        overrides["endpoint_url"] = overrides.pop("endpoint")
    if "upstream" in overrides:
        overrides["upstream_model"] = overrides.pop("upstream")
    base.update(overrides)
    return base


def _synth_local_slot(model_id: str, upstream: str = "synth-local-primary") -> dict[str, Any]:
    return {
        **_synth_cloud_slot(
            model_id,
            provider="local_gpu",
            endpoint="http://localhost:11434/v1",
            upstream=upstream,
            latency_p95_ms=1500,
            timeout_seconds=120,
        ),
        "adapter_type": "ollama",
        "privacy_tier": "local_only",
        "rpm_limit": 0,
        "tpm_limit": 0,
    }


def _http_text_response(content: str) -> HttpTransportResponse:
    body = json.dumps(
        {
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 20},
        }
    )
    return HttpTransportResponse(200, body, {}, 12)


class TestReviewerCanaryVerdictCompliance(unittest.TestCase):
    """Verify reviewer-canary structured verdicts avoid audit_verdict_invalid misclassification."""

    def test_extract_and_normalize_canary_verdicts_across_baseline_and_fenced_specialist(
        self,
    ) -> None:
        baseline = normalize_canary_audit_verdict(
            {"verdict": "APPROVED", "plain_english_summary": "Candidate aligns cleanly."}
        )
        self.assertIsNotNone(baseline)
        assert baseline is not None
        self.assertEqual(validate_audit_verdict(baseline), [])
        self.assertEqual(baseline["verdict"], "approved")
        self.assertTrue(baseline["agreed"])

        wrapped_specialist = (
            "Review note {draft inspected}:\n"
            "```json\n"
            '{"verdict": "changes_requested", "specialist_id": "adversarial_defect_hunter", '
            '"checklist_evidence": [{"check_id": "contradiction_scan", "status": "fail", '
            '"entry_id": "synth-tool", "evidence": "Mutable tool marked cacheable."}], '
            '"defects": [{"entry_id": "synth-tool", "detail": "Set cacheable=false."}], '
            '"plain_english_summary": "Mutable tool requires confirmation and cacheable=false."}\n'
            "```\n"
        )
        extracted = extract_structured_verdict_json(wrapped_specialist)
        self.assertIsNotNone(extracted)
        assert extracted is not None
        self.assertEqual(extracted["verdict"], "changes_requested")
        normalized = normalize_canary_audit_verdict(wrapped_specialist)
        self.assertIsNotNone(normalized)
        assert normalized is not None
        self.assertEqual(validate_audit_verdict(normalized), [])
        self.assertFalse(normalized["agreed"])
        self.assertIn("Set cacheable=false.", normalized["mismatches"])

        # Unparseable prose without structured verdict fields stays None (fail closed).
        self.assertIsNone(normalize_canary_audit_verdict("Plain narrative with zero JSON."))

    def test_canary_runner_clears_audit_verdict_invalid_and_recovers_fenced_responses(
        self,
    ) -> None:
        models = {"models": [_synth_cloud_slot("synth-canary-slot")]}
        cases = build_reviewer_canary_cases()
        clean_base = next(
            c for c in cases if c["canary_mode"] == "baseline" and c["canary_label"] == "clean"
        )
        poisoned_base = next(
            c for c in cases if c["canary_mode"] == "baseline" and c["canary_label"] == "poisoned"
        )
        poisoned_assist = next(
            c
            for c in cases
            if c["canary_mode"] == "skill_assisted" and c["canary_label"] == "poisoned"
        )
        seen_systems: list[str] = []

        def fake_http(_u: str, _h: Any, body: bytes, _t: float) -> HttpTransportResponse:
            req = json.loads(body.decode("utf-8"))
            seen_systems.append(str(req["messages"][0]["content"]))
            user_msg = str(req["messages"][-1]["content"])
            if "checklist_evidence" in user_msg:
                # Prose-wrapped JSON that raw json.loads would reject as invalid_response.
                return _http_text_response(
                    "Audit summary:\n```json\n"
                    '{"verdict":"changes_requested","specialist_id":"adversarial_defect_hunter",'
                    '"checklist_evidence":[{"check_id":"contradiction_scan","status":"fail",'
                    '"entry_id":"synth-x","evidence":"Defect detected."}],'
                    '"defects":[{"entry_id":"synth-x","detail":"Fix safety flag."}],'
                    '"plain_english_summary":"Caught mutable safety contradiction."}\n```'
                )
            return _http_text_response(
                json.dumps({"verdict": "approved", "plain_english_summary": "Verified clean."})
            )

        shared = {
            "models_catalog": models,
            "secrets_catalog": {"adapters": []},
            "http_transport": fake_http,
        }
        for case, expected_pass, expected_reason in (
            (clean_base, True, None),
            (poisoned_base, False, "rubber_stamp_approval"),
            (poisoned_assist, True, None),
        ):
            job = {
                "pass_index": 1,
                "tested_role": "drafter",
                "slot_id": "synth-canary-slot",
                "display_slot_id": "synth-canary-slot",
                "checker_slot_id": "deterministic_canary_grader",
                "case": case,
            }
            report = run_reviewer_canary_job(
                case,
                slot_id="synth-canary-slot",
                step_name=str(case["step_name"]),
                drafter_overrides=None,
                shared_loop_kwargs=shared,
            )
            self.assertTrue(report["canary_verdict_valid"])
            metric = attach_reviewer_canary_grade(extract_run_metric(job, report), job, report)
            self.assertTrue(metric["verdict_valid"])
            self.assertEqual(metric["benchmark_passed"], expected_pass)
            self.assertEqual(metric["failure_reason"], expected_reason)
            self.assertNotEqual(metric["failure_reason"], "audit_verdict_invalid")
        # Baseline system prompt aligns to baseline contract without conflicting specialist fields.
        self.assertIn("plain_english_summary", seen_systems[0])
        self.assertIn("checklist_evidence", seen_systems[2])


class TestLocalScopeRoundRobinCoverage(unittest.TestCase):
    """Verify --scope local discovers installed tags and round-robins passes under caps."""

    def test_discovers_extra_local_tags_and_round_robins_passes_under_wall_clock_cap(
        self,
    ) -> None:
        models = {"models": [_synth_local_slot("synth-local-primary-slot", "synth-tag-1")]}

        def fake_doctor(*_a: Any, **_k: Any) -> dict[str, Any]:
            return {
                "status": "ready_local_only",
                "ready_local_slots": ["synth-local-primary-slot"],
                "ready_cloud_slots": [],
                "paused_slots": [],
                "discovered_local_models": [
                    "synth-tag-1",
                    "synth-tag-2",
                    "synth-tag-3",
                    "synth-embed-v1",
                ],
                "resolved_local_models": {"synth-local-primary-slot": "synth-tag-1"},
                "resolved_local_endpoints": {
                    "synth-local-primary-slot": "http://localhost:11434/v1"
                },
                "local_runtimes": [
                    {
                        "adapter_type": "ollama",
                        "slot_ids": ["synth-local-primary-slot"],
                        "endpoint_url": "http://localhost:11434/v1",
                        "reachable": True,
                        "installed_models": [
                            "synth-tag-1",
                            "synth-tag-2",
                            "synth-tag-3",
                            "synth-embed-v1",
                        ],
                    }
                ],
                "slot_diagnostics": [],
                "usage_snapshot": None,
            }

        disc = discover_sweep_slots(
            scope="local",
            models_catalog=models,
            secrets_catalog={"adapters": []},
            doctor_runner=fake_doctor,
        )
        discovered_tags = [item["upstream_model"] for item in disc["discovered_local_variants"]]
        self.assertEqual(discovered_tags, ["synth-tag-2", "synth-tag-3"])

        # Synthetic wall-clock advances 4.0s per job; cap at 13.0s allows 4 jobs across passes=3.
        fake_now = [0.0]
        seen_tags: list[str] = []

        def fake_loop(_p: str, _i: str, **kw: Any) -> dict[str, Any]:
            ovr = kw.get("drafter_overrides") or {}
            tag = str(ovr.get("upstream_model") or "synth-tag-1")
            seen_tags.append(tag)
            fake_now[0] += 4.0
            return {
                "status": "ok",
                "agreement_status": "agreed",
                "drafter": {"status": "ok", "upstream_model": tag, "latency_ms": 40},
                "mismatch_checker": {
                    "status": "ok",
                    "parsed_json": {
                        "verdict": "approved",
                        "agreed": True,
                        "mismatches": [],
                        "unverified_claims": [],
                        "scope_violations": [],
                        "blocking_gate_ids": [],
                        "confidence": 0.9,
                        "plain_english_summary": "Verified.",
                    },
                },
                "gates": {"passed": True},
                "metrics": {"total_latency_ms": 40},
                "rl_trajectory_record": {"reward_signal": 1.0},
            }

        tracker = CycleBudgetTracker(
            CycleBudgetConfig(
                max_wall_clock_seconds=13.0,
                halt_conditions=("wall_clock_cap_reached",),
            ),
            clock=lambda: fake_now[0],
        )
        report = run_eval_sweep(
            scope="local",
            passes=3,
            max_cases=1,
            models_catalog=models,
            secrets_catalog={"adapters": []},
            doctor_runner=fake_doctor,
            gate_loop_runner=fake_loop,
            budget_tracker=tracker,
        )
        self.assertTrue(report["halted"])
        self.assertEqual(report["halt_reason"], "wall_clock_cap_reached")
        # Pass 1 hit all 3 discovered tags before Pass 2 revisited synth-tag-1!
        self.assertEqual(seen_tags[:3], ["synth-tag-1", "synth-tag-2", "synth-tag-3"])
        self.assertEqual(len(set(seen_tags)), 3)
        self.assertFalse(report["catalogs_mutated"])

    def test_schedule_sweep_jobs_round_robins_multiple_local_slots_across_passes(self) -> None:
        discovery = {
            "scope": "local",
            "selected_slots": ["synth-local-a", "synth-local-b"],
            "all_ready_slots": ["synth-local-a", "synth-local-b"],
            "all_ready_local_slots": ["synth-local-a", "synth-local-b"],
            "all_ready_cloud_slots": [],
            "resolved_local_models": {"synth-local-a": "synth-m-a", "synth-local-b": "synth-m-b"},
            "slot_upstream_models": {"synth-local-a": "synth-m-a", "synth-local-b": "synth-m-b"},
        }
        cases = [
            {
                "case_id": f"synth-c{i}",
                "step_name": f"synth_step_{i}",
                "prompt": "p",
                "input_text": "i",
                "checker_prompt": "cp",
            }
            for i in (1, 2)
        ]
        jobs = schedule_sweep_jobs(
            discovery, cases, passes=2, checker_slot_id=None, rotate_checker=False
        )
        order = [(j["pass_index"], j["slot_id"]) for j in jobs]
        self.assertEqual(
            order,
            [
                (1, "synth-local-a"),
                (1, "synth-local-a"),
                (1, "synth-local-b"),
                (1, "synth-local-b"),
                (2, "synth-local-a"),
                (2, "synth-local-a"),
                (2, "synth-local-b"),
                (2, "synth-local-b"),
            ],
        )


class TestCloudTimeoutAndSlowLaneIsolation(unittest.TestCase):
    """Verify slow-lane per-call timeout clamping, cooldown isolation, and short-circuiting."""

    def test_timeout_clamping_and_short_circuit_thresholds(self) -> None:
        slow_slot = _synth_cloud_slot("synth-cloud-slow", latency_p95_ms=2800, timeout_seconds=90)
        fast_slot = _synth_cloud_slot("synth-cloud-fast", latency_p95_ms=800, timeout_seconds=30)
        self.assertTrue(is_slow_lane_slot(slow_slot))
        self.assertFalse(is_slow_lane_slot(fast_slot))

        now_box = [100.0]
        tracker = CycleBudgetTracker(
            CycleBudgetConfig(
                max_wall_clock_seconds=20.0,
                max_latency_ms=120_000,
                halt_conditions=("wall_clock_cap_reached",),
            ),
            clock=lambda: now_box[0],
        )
        now_box[0] = 112.0  # 8.0s wall-clock remaining.
        ctx = {"models_catalog": {"models": [slow_slot, fast_slot]}}
        clamped = effective_job_timeout_seconds(ctx, tracker, slot_id="synth-cloud-slow")
        self.assertAlmostEqual(clamped or 0.0, 8.0, places=3)
        ovr = clamp_role_timeout_override({"upstream_model": "synth-x"}, clamped)
        assert ovr is not None
        self.assertEqual(ovr["timeout_seconds"], 8)

        # Short-circuit: 1 timeout for variants, 2 consecutive for established slots.
        sc = SlotFaultShortCircuit()
        var_job = {
            "slot_id": "synth-cloud-slow",
            "display_slot_id": "synth-cloud-slow[synth-var]",
            "upstream_model_override": "synth-var",
            "is_exploration_variant": True,
        }
        to_metric = {
            "fault_owner": "drafter",
            "job_timed_out": True,
            "failure_reason": "provider_timeout",
        }
        self.assertTrue(sc.maybe_trip_from_metric(var_job, to_metric))
        self.assertEqual(
            sc.snapshot()["synth-cloud-slow[synth-var]"]["reason"], TIMEOUT_SHORT_CIRCUIT_REASON
        )

        est_job = {"slot_id": "synth-cloud-slow", "display_slot_id": "synth-cloud-slow"}
        self.assertFalse(sc.maybe_trip_from_metric(est_job, to_metric))
        self.assertFalse(sc.is_tripped(est_job))
        self.assertTrue(sc.maybe_trip_from_metric(est_job, to_metric))
        self.assertTrue(sc.is_tripped(est_job))

    def test_slow_slot_timeout_isolates_cooldown_without_stalling_fast_sibling_or_budget(
        self,
    ) -> None:
        slow_slot = _synth_cloud_slot(
            "synth-cloud-slow",
            provider="synth-prov-slow",
            endpoint="https://slow.invalid/v1",
            latency_p95_ms=2800,
            timeout_seconds=90,
        )
        fast_slot = _synth_cloud_slot(
            "synth-cloud-fast",
            provider="synth-prov-fast",
            endpoint="https://fast.invalid/v1",
            latency_p95_ms=700,
            timeout_seconds=30,
        )
        slow_calls = 0
        fast_calls = 0

        def fake_loop(_p: str, _i: str, **kw: Any) -> dict[str, Any]:
            nonlocal slow_calls, fast_calls
            sid = str(kw["drafter_slot_id"])
            if sid == "synth-cloud-slow":
                slow_calls += 1
                time.sleep(0.35)
                return {}
            fast_calls += 1
            return {
                "status": "ok",
                "agreement_status": "agreed",
                "drafter": {"status": "ok", "model_id": sid, "latency_ms": 10},
                "mismatch_checker": {
                    "status": "ok",
                    "parsed_json": {
                        "verdict": "approved",
                        "agreed": True,
                        "mismatches": [],
                        "unverified_claims": [],
                        "scope_violations": [],
                        "blocking_gate_ids": [],
                        "confidence": 0.95,
                        "plain_english_summary": "Aligned.",
                    },
                },
                "gates": {"passed": True},
                "metrics": {"total_latency_ms": 10},
                "rl_trajectory_record": {"reward_signal": 1.0},
            }

        with tempfile.TemporaryDirectory() as tmp:
            governor = QuotaGovernor(
                AimdPolicy(1, 0.5, 1, 4, 30, ()),
                state_path=Path(tmp) / "quota.json",
            )
            tracker = CycleBudgetTracker(
                CycleBudgetConfig(
                    max_wall_clock_seconds=5.0,
                    halt_conditions=("wall_clock_cap_reached",),
                )
            )
            ctx: dict[str, Any] = {
                "local_slot_set": set(),
                "models_catalog": {"models": [slow_slot, fast_slot]},
                "backends": {},
                "preferred_secret_backend": None,
                "gate_loop_runner": fake_loop,
                "custom_gate_loop_runner": True,
                "trajectory_log_path": None,
                "catalogs_dir": None,
                "discovery": {"scope": "cloud"},
                "budget_tracker": tracker,
                "quota_governor": governor,
                "job_timeout_seconds": 0.08,
                "cooldown_skip_threshold_seconds": 5.0,
                "rotate_checker": False,
                "shared_loop_kwargs": {},
            }
            case = {
                "case_id": "synth-case",
                "step_name": "synth_step",
                "prompt": "p",
                "input_text": "i",
                "checker_prompt": "cp",
            }
            jobs = [
                {
                    "pass_index": i,
                    "tested_role": "drafter",
                    "slot_id": sid,
                    "display_slot_id": sid,
                    "checker_slot_id": "synth-cloud-fast",
                    "case": {**case, "case_id": f"synth-c{i}"},
                }
                for i in (1, 2, 3)
                for sid in ("synth-cloud-slow", "synth-cloud-fast")
            ]
            started = time.monotonic()
            runs = run_scheduled_jobs(jobs, ctx=ctx, max_concurrency=4)
            elapsed = time.monotonic() - started
            # Isolated 1st timeout drops concurrency; streak 2 opens backoff and trips
            # slot_timeout_threshold so job 3 is skipped cleanly without stalling siblings.
            self.assertEqual(slow_calls, 2)
            self.assertEqual(fast_calls, 3)
            self.assertLess(elapsed, 2.0)
            slow_runs = [r for r in runs if r["slot_id"] == "synth-cloud-slow"]
            slow_reasons = [r["failure_reason"] for r in slow_runs]
            self.assertEqual(Counter(slow_reasons), {"request_timeout": 2})
            self.assertEqual(
                ctx["short_circuited_slots"]["synth-cloud-slow"]["reason"],
                "timeout_short_circuit",
            )
            self.assertEqual(ctx["short_circuited_slots"]["synth-cloud-slow"]["skipped_jobs"], 1)
            self.assertTrue(
                any(row["cooldown_seconds"] > 0.0 for row in governor.status()["slot_cooldowns"])
            )
            self.assertFalse(tracker.halted)


class TestRetiredModelDiscoveryHygiene(unittest.TestCase):
    """Verify reappeared retired models stay outside recovery pools until explicitly cleared."""

    def test_reappeared_retired_excluded_by_default_and_revoked_on_http_404(self) -> None:
        args = build_eval_sweep_arg_parser().parse_args(
            ["--explore-discovered", "--clear-retired-model", "synth-prov-a|synth/retired-fn"]
        )
        self.assertEqual(args.clear_retired_model, ["synth-prov-a|synth/retired-fn"])

        models = {
            "models": [
                _synth_cloud_slot(
                    "synth-slot-a",
                    provider="synth-prov-a",
                    endpoint="https://a.invalid/v1",
                    upstream="synth/base-chat",
                )
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalogs = root / "catalogs"
            catalogs.mkdir(parents=True, exist_ok=True)
            (catalogs / "models_retired.json").write_text(
                json.dumps(
                    {
                        "retired_models": [
                            {
                                "slot_id": "synth-retired-slot",
                                "provider": "synth-prov-a",
                                "upstream_model": "synth/retired-fn",
                                "retired_reason": "deprecated_or_unavailable",
                                "retired_at": "2026-12-20",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            (catalogs / "onboarding_profiles.json").write_text(
                json.dumps({"non_chat_model_patterns": ["embed"], "profiles": []}),
                encoding="utf-8",
            )
            cache_path = root / "ledger" / "provider_models_cache.json"
            state_path = root / "ledger" / "explore_state.json"
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "providers": {
                            "synth-prov-a|https://a.invalid/v1": {
                                "provider": "synth-prov-a",
                                "endpoint_url": "https://a.invalid/v1",
                                "reachable": True,
                                "discovered_models": [
                                    "synth/base-chat",
                                    "synth/retired-fn",
                                    "synth/new-chat-v2",
                                ],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            # 1. Default exploration keeps reappeared retired model out of recovery_variants.
            plan_default = plan_exploration_rotation(
                models,
                ["synth-slot-a"],
                workspace_root=root,
                provider_cache_path=cache_path,
                explore_state_path=state_path,
                quota_state={},
                now=1_000.0,
            )
            self.assertEqual(plan_default["recovery_variants"], [])
            self.assertEqual(
                [v["upstream_model"] for v in plan_default["explore_variants"]],
                ["synth/new-chat-v2"],
            )
            self.assertEqual(
                plan_default["skipped_retired_models"], ["synth-prov-a|synth/retired-fn"]
            )
            self.assertFalse(plan_default["catalogs_mutated"])

            # 2. Explicit clearance admits the retired model into recovery_variants.
            state = load_explore_state(state_path)
            self.assertTrue(
                clear_retired_model_for_recovery(
                    state, provider="synth-prov-a", upstream_model="synth/retired-fn"
                )
            )
            save_explore_state(state_path, state)
            plan_cleared = plan_exploration_rotation(
                models,
                ["synth-slot-a"],
                workspace_root=root,
                provider_cache_path=cache_path,
                explore_state_path=state_path,
                quota_state={},
                now=1_001.0,
            )
            self.assertEqual(
                [v["upstream_model"] for v in plan_cleared["recovery_variants"]],
                ["synth/retired-fn"],
            )
            self.assertEqual(plan_cleared["skipped_retired_models"], [])

            # 3. HTTP 404 missing-function failure revokes clearance and applies cooldown.
            recorded = sync_degraded_cooldowns_from_runs(
                [
                    {
                        "slot_id": "synth-slot-a[synth/retired-fn]",
                        "base_slot_id": "synth-slot-a",
                        "upstream_model_override": "synth/retired-fn",
                        "status": "blocked",
                        "failure_reason": "http_404",
                        "last_http_status": 404,
                        "last_error_reason": "HTTP 404: Function not found",
                        "dead_model": True,
                        "fault_class": "UPSTREAM_MODEL_DEPRECATED",
                    }
                ],
                models_catalog=models,
                explore_state_path=state_path,
                now=1_002.0,
            )
            self.assertEqual(len(recorded), 1)
            reloaded = load_explore_state(state_path)
            self.assertEqual(reloaded["cleared_retired_models"], [])
            self.assertIn("synth-prov-a|synth/retired-fn", reloaded["degraded_cooldowns"])

            # Even after the 24h cooldown expires, retired model stays out until re-cleared!
            plan_after_expiry = plan_exploration_rotation(
                models,
                ["synth-slot-a"],
                workspace_root=root,
                provider_cache_path=cache_path,
                explore_state_path=state_path,
                quota_state={},
                now=100_000.0,
            )
            self.assertEqual(plan_after_expiry["recovery_variants"], [])
            self.assertEqual(
                plan_after_expiry["skipped_retired_models"], ["synth-prov-a|synth/retired-fn"]
            )


if __name__ == "__main__":
    unittest.main()
