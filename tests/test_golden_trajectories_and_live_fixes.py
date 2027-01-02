"""Tests for golden trajectories, dynamic skill injection, and live run fixes."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from collections.abc import Mapping
from contextlib import redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.contracts import SecretResolver, SecretValue, parse_secret_ref
from adapters.dogfood_parts.context import _build_drafter_input
from adapters.eval_parts.benchmarks.golden_trajectories import (
    evaluate_golden_trajectory,
    evaluate_golden_trajectory_suite,
    format_golden_trajectory_report,
    load_golden_trajectories,
    normalize_run_trace,
)
from adapters.eval_parts.cli import main as eval_sweep_main
from adapters.eval_parts.execution.runner import run_eval_sweep
from adapters.eval_parts.scheduling.cases import build_eval_cases
from adapters.eval_parts.scheduling.exploration import (
    DEFAULT_EXPLORE_MAX_OUTPUT_TOKENS,
    plan_exploration_rotation,
)
from adapters.eval_parts.scoring.digest import summarize_sweep_results
from adapters.eval_parts.scoring.scoreboard import format_actionable_scoreboard
from adapters.model_check_parts.fault_attribution import FAULT_UPSTREAM_PROVIDER
from adapters.model_check_parts.runner import run_model_check
from adapters.model_check_parts.skill_injection import (
    load_skill_contracts,
    render_skill_contracts_section,
)
from adapters.transport import HttpTransportResponse
from adapters.triage_parts.items import make_item
from adapters.triage_parts.prompts import audit_prompt, classify_prompt, draft_prompt, repair_prompt
from adapters.triage_parts.publish import PublishHooks, PublishJob, publish_approved_batch
from adapters.triage_parts.summary import format_triage_summary

from mprovenAI.harness.gates import negative_framing_detector


def _synth_slot(**extra: Any) -> dict[str, Any]:
    return {
        "model_id": "synth_slot",
        "provider": "synth_prov",
        "adapter_type": "openai_compatible",
        "endpoint_url": "https://synth.example.invalid/v1",
        "upstream_model": "synth-model-a",
        "api_path": "/chat/completions",
        "health_paths": ["/models"],
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "secret_ref": "secret://local_env/workspace/alpha_key",
        "fallback_chain": [],
        "context_window": 32768,
        "max_output_tokens": 8192,
        "supports_structured_outputs": True,
        "supports_tool_calling": True,
        "supports_vision": False,
        "reasoning_effort": "low",
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "tier": "balanced",
        "privacy_tier": "cloud_zero_retention",
        "rpm_limit": 40,
        "tpm_limit": 200000,
        "temperature": 0.0,
        "top_p": 1.0,
        "stop_sequences": [],
        "timeout_seconds": 60,
        "status": "planned",
        **extra,
    }


class _BitwardenOnlyResolver(SecretResolver):
    """Test resolver that succeeds strictly for ``bitwarden`` secret:// URIs."""

    adapter_id = "bitwarden"

    def __init__(self) -> None:
        self.seen_refs: list[str] = []

    def supports_environment(self, environment: str) -> bool:
        return environment == "local"

    def resolve(self, secret_ref: str, *, environment: str = "local") -> SecretValue:
        _ = environment
        self.seen_refs.append(secret_ref)
        parsed = parse_secret_ref(secret_ref)
        if parsed.adapter_id != "bitwarden":
            raise KeyError(f"missing secret in backend {parsed.adapter_id}")
        return SecretValue("synth-bw-token", ref=secret_ref)


class GoldenTrajectoryEvaluationTests(unittest.TestCase):
    """Verify full-run golden trajectory contracts, evaluator, CLI, and regression catching."""

    def test_live_catalog_loads_validates_and_passes_reference_suite_and_cli(self) -> None:
        catalog = load_golden_trajectories()
        self.assertGreaterEqual(len(catalog["trajectories"]), 4)
        report = evaluate_golden_trajectory_suite(catalog, split="all")
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["passed_trajectories"], report["total_trajectories"])
        self.assertFalse(report["catalogs_mutated"])
        card = format_golden_trajectory_report(report)
        self.assertIn("Golden Trajectory Evaluation", card)
        self.assertEqual(negative_framing_detector(card), [])

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = eval_sweep_main(["--golden-trajectories", "--split", "all", "--json"])
        self.assertEqual(code, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["mode"], "golden_trajectories")
        self.assertEqual(parsed["status"], "ok")

    def test_catches_tool_context_state_diff_redaction_budget_and_final_state_regressions(
        self,
    ) -> None:
        spec: dict[str, Any] = {
            "trajectory_id": "synth_full_contract",
            "title": "Synthetic Full Contract",
            "domain": "dogfood_patch",
            "split": "dev",
            "status": "active",
            "assertions": {
                "tool_calls": {
                    "subsequence": ["mcp-workspace-reader", "sandboxed_command_runner"],
                    "unordered_contains": ["workspace-text-search"],
                    "forbidden": ["unscoped_shell"],
                    "count_range": {"min": 2, "max": 4},
                },
                "retrieved_context": {
                    "must_include_paths": ["adapters/a.py"],
                    "must_not_include_paths": [".env"],
                    "max_projection_tokens": 1000,
                },
                "state_path": "^load->draft->verify->ADVANCED$",
                "final_diff": {
                    "must_touch": ["adapters/a.py"],
                    "must_not_touch": ["catalogs/models.json"],
                    "changed_lines_range": {"min": 1, "max": 20},
                },
                "telemetry_redaction": {"require_zero_secrets": True, "require_zero_pii": True},
                "budget_bounds": {
                    "max_tokens": 2000,
                    "max_cost_usd": 0.05,
                    "max_wall_clock_ms": 5000,
                },
                "final_state": "ADVANCED",
            },
        }
        good_trace: dict[str, Any] = {
            "tool_calls": [
                "mcp-workspace-reader",
                "workspace-text-search",
                "sandboxed_command_runner",
            ],
            "retrieved_context": {"paths": ["adapters/a.py"], "projection_tokens": 500},
            "state_transitions": ["load", "draft", "verify", "ADVANCED"],
            "final_diff": {"touched_files": ["adapters/a.py"], "changed_lines": 8},
            "telemetry_summary": "Clean redacted summary.",
            "budget": {"total_tokens": 900, "cost_usd": 0.01, "wall_clock_ms": 1200},
            "final_state": "ADVANCED",
        }
        self.assertTrue(evaluate_golden_trajectory(spec, good_trace)["passed"])

        bad_trace = {
            "tool_calls": ["sandboxed_command_runner", "mcp-workspace-reader", "unscoped_shell"],
            "retrieved_context": {"paths": [".env"], "projection_tokens": 1500},
            "state_transitions": ["load", "skip_verify", "BLOCKED"],
            "final_diff": {"touched_files": ["catalogs/models.json"], "changed_lines": 50},
            "telemetry_summary": f"Leaked {''.join(['sk-', 'A' * 24])} user@example.com",
            "budget": {"total_tokens": 4000, "cost_usd": 0.5, "wall_clock_ms": 9999},
            "final_state": "BLOCKED",
        }
        res = evaluate_golden_trajectory(spec, bad_trace)
        self.assertFalse(res["passed"])
        failed = set(res["failed_assertions"])
        for expected_fail in (
            "tool_calls.subsequence",
            "tool_calls.unordered_contains",
            "tool_calls.forbidden",
            "retrieved_context.must_include_paths",
            "retrieved_context.must_not_include_paths",
            "retrieved_context.max_projection_tokens",
            "state_path",
            "final_diff.must_touch",
            "final_diff.must_not_touch",
            "final_diff.changed_lines_range",
            "telemetry_redaction",
            "budget_bounds.max_tokens",
            "budget_bounds.max_cost_usd",
            "budget_bounds.max_wall_clock_ms",
            "final_state",
        ):
            self.assertIn(expected_fail, failed)

    def test_normalizes_dogfood_result_and_loads_jsonl_trace_input(self) -> None:
        dogfood_like = {
            "trajectory_id": "dogfood_surgical_patch_advanced",
            "status": "ready_for_approval",
            "changed_files": ["adapters/eval_parts/scoreboard.py"],
            "diff_preview": "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+new\n",
            "target_files": ["adapters/eval_parts/scoreboard.py"],
            "input_tokens": 600,
            "output_tokens": 200,
            "verification": {
                "tool_receipts": [
                    {"tool_id": "mcp-workspace-reader"},
                    {"tool_id": "workspace-text-search"},
                    {"tool_id": "sandboxed_command_runner"},
                ]
            },
            "state_transitions": [
                "load_context",
                "draft",
                "apply_patch",
                "verify",
                "review",
                "ADVANCED",
            ],
            "budget_guardrails": {
                "total_tokens_used": 800,
                "estimated_cost_usd": 0.01,
                "elapsed_ms": 2100,
            },
        }
        norm = normalize_run_trace(dogfood_like)
        self.assertEqual(norm["final_state"], "ADVANCED")
        self.assertEqual(norm["changed_lines"], 2)
        with tempfile.TemporaryDirectory() as tmp:
            trace_file = Path(tmp) / "traces.jsonl"
            trace_file.write_text(json.dumps(dogfood_like) + "\n", encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = eval_sweep_main(
                    [
                        "--golden-trajectories",
                        "--trajectory-input",
                        str(trace_file),
                        "--trajectory-id",
                        "dogfood_surgical_patch_advanced",
                        "--json",
                    ]
                )
            self.assertEqual(code, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["trace_source"], "supplied")
            self.assertEqual(payload["passed_trajectories"], 1)


class DynamicSkillInjectionTests(unittest.TestCase):
    """Verify live skill contracts load dynamically and inject into eval, triage, and dogfood."""

    def test_loads_and_injects_skill_contracts_across_eval_triage_and_dogfood(self) -> None:
        contracts = load_skill_contracts(["catalog-entry-onboarding", "strict-json-self-repair"])
        self.assertEqual(len(contracts), 2)
        self.assertTrue(contracts[0]["output_contract"])
        section = render_skill_contracts_section(["catalog-entry-onboarding"])
        self.assertIn("Skill catalog-entry-onboarding:", section)
        self.assertIn("Output contract:", section)
        self.assertIn("Exit:", section)
        self.assertEqual(negative_framing_detector(section), [])

        # eval_sweep --include-skills injects full skill contract fields.
        cases = build_eval_cases(include_skills=True, max_cases=3)
        skill_case = next(c for c in cases if c["kind"] == "skill")
        self.assertIn(f"Skill {skill_case['skill_id']}:", skill_case["input_text"])
        self.assertIn("Context:", skill_case["input_text"])
        self.assertIn("Exit:", skill_case["input_text"])

        # triage prompts inject structured skill contracts affirmatively.
        item = make_item(
            source_type="path", source_ref="idea.md", title="Skill Idea", raw_text="Compact digest."
        )
        for rendered in (
            classify_prompt(item, "ids"),
            draft_prompt([item], "ids", "## Envelope"),
            audit_prompt({"skills": []}),
            repair_prompt({"skills": []}, ["Add required field."], "## Envelope"),
        ):
            self.assertIn("Active skill contracts:", rendered)
            self.assertIn("Exit:", rendered)
            self.assertEqual(negative_framing_detector(rendered), [])

        # dogfood drafting prompt injects core skills on attempt 1 and self-repair on retry.
        attempt1 = _build_drafter_input({"task": "Update helper.", "attempt": 1, "max_attempts": 2})
        attempt2 = _build_drafter_input({"task": "Update helper.", "attempt": 2, "max_attempts": 2})
        self.assertIn("Skill scope-to-projected-slice:", attempt1)
        self.assertIn("Skill strict-json-self-repair:", attempt2)
        self.assertEqual(negative_framing_detector(attempt1), [])
        self.assertEqual(negative_framing_detector(attempt2), [])


class LiveFaultAttributionScoreboardAndExplorationFixesTests(unittest.TestCase):
    """Verify sibling secret handoff, degraded-400 classification, scoreboard details, and caps."""

    def test_sibling_probe_preserves_bitwarden_backend_and_classifies_degraded_400(self) -> None:
        models = {
            "models": [
                _synth_slot(
                    model_id="synth_nim_a",
                    provider="prov_nim",
                    upstream_model="synth/degraded-a",
                    secret_ref="secret://local_env/workspace/nim_key",
                ),
                _synth_slot(
                    model_id="synth_nim_b",
                    provider="prov_nim",
                    upstream_model="synth/healthy-b",
                    secret_ref="secret://local_env/workspace/nim_key",
                ),
            ]
        }
        bw_resolver = _BitwardenOnlyResolver()

        def degraded_transport(
            _u: str, _h: Mapping[str, str], body: bytes, _t: int
        ) -> HttpTransportResponse:
            req = json.loads(body.decode("utf-8"))
            if req.get("model") == "synth/healthy-b":
                return HttpTransportResponse(
                    200, json.dumps({"choices": [{"message": {"content": "OK"}}]}), {}
                )
            return HttpTransportResponse(
                400,
                json.dumps({"detail": "DEGRADED function cannot be invoked right now"}),
                {},
            )

        rep = run_model_check(
            "synth_nim_a",
            "Draft JSON.",
            models_catalog=models,
            secret_resolver=bw_resolver,
            secret_ref_override="secret://bitwarden/workspace/nim_key",
            http_transport=degraded_transport,
        )
        # Sibling probe preserved bitwarden backend -> HTTP 200, not HTTP None!
        self.assertEqual(rep["fault_attribution"]["sibling_probe"]["status_code"], 200)
        self.assertTrue(
            all(ref.startswith("secret://bitwarden/") for ref in bw_resolver.seen_refs),
            bw_resolver.seen_refs,
        )
        # DEGRADED message on HTTP 400 -> UPSTREAM_PROVIDER_FAULT (not INTERNAL_PARAM)!
        self.assertEqual(rep["error"]["fault_class"], FAULT_UPSTREAM_PROVIDER)

    def test_scoreboard_always_displays_error_reason_and_fault_class_without_json(self) -> None:
        run_row = {
            "slot_id": "synth_nim_a",
            "base_slot_id": "synth_nim_a",
            "case_id": "c1",
            "status": "blocked",
            "agreement_status": "blocked",
            "verdict_valid": False,
            "fault_owner": "drafter",
            "latency_ms": 110,
            "input_tokens": 10,
            "output_tokens": 0,
            "rate_limited": False,
            "billing_required": False,
            "dead_model": False,
            "transient_error": False,
            "checker_infra": False,
            "failure_reason": "http_400",
            "fault_class": FAULT_UPSTREAM_PROVIDER,
            "last_http_status": 400,
            "last_error_reason": "HTTP 400: DEGRADED function cannot be invoked",
            "reward_signal": -1.0,
        }
        summary = summarize_sweep_results([run_row])
        board = format_actionable_scoreboard({"summary": summary, "runs": [run_row]})
        self.assertIn("[UPSTREAM_PROVIDER_FAULT]", board)
        self.assertIn("DEGRADED function cannot be invoked", board)
        self.assertIn("upstream_provider_fault (http_400)", board)

    def test_exploration_clamps_max_output_tokens_and_honors_max_per_provider(self) -> None:
        models = {
            "models": [
                _synth_slot(
                    model_id="synth_cohere",
                    provider="cohere",
                    upstream_model="synth-base-cohere",
                    max_output_tokens=8192,
                ),
                _synth_slot(
                    model_id="synth_groq",
                    provider="groq",
                    upstream_model="synth-base-groq",
                    max_output_tokens=8192,
                ),
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / "ledger" / "provider_models_cache.json"
            state = root / "ledger" / "explore_state.json"
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "ttl_seconds": 86400,
                        "providers": {
                            "cohere|https://synth.example.invalid/v1": {
                                "provider": "cohere",
                                "endpoint_url": "https://synth.example.invalid/v1",
                                "reachable": True,
                                "discovered_models": [
                                    "synth-base-cohere",
                                    "synth-new-c1",
                                    "synth-new-c2",
                                    "synth-new-c3",
                                ],
                            },
                            "groq|https://synth.example.invalid/v1": {
                                "provider": "groq",
                                "endpoint_url": "https://synth.example.invalid/v1",
                                "reachable": True,
                                "discovered_models": [
                                    "synth-base-groq",
                                    "synth-new-g1",
                                    "synth-new-g2",
                                ],
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            plan = plan_exploration_rotation(
                models,
                ["synth_cohere", "synth_groq"],
                established_count=2,
                split_spec="50/50/0",
                max_candidates=6,
                max_per_provider=1,
                workspace_root=root,
                provider_cache_path=cache,
                explore_state_path=state,
                quota_state={},
                now=1000.0,
            )
            self.assertEqual(len(plan["explore_variants"]), 2)
            self.assertEqual(
                sorted(v["provider"] for v in plan["explore_variants"]),
                ["cohere", "groq"],
            )

            seen_overrides: list[Mapping[str, Any] | None] = []

            def fake_doctor(*_a: Any, **_k: Any) -> dict[str, Any]:
                return {
                    "status": "ready_cloud_only",
                    "ready_local_slots": [],
                    "ready_cloud_slots": ["synth_cohere", "synth_groq"],
                    "paused_slots": [],
                    "slot_diagnostics": [],
                    "usage_snapshot": None,
                }

            def fake_loop(_p: str, _i: str, **kw: Any) -> dict[str, Any]:
                ovr = kw.get("drafter_overrides")
                if isinstance(ovr, Mapping) and ovr.get("upstream_model"):
                    seen_overrides.append(ovr)
                return {
                    "status": "ok",
                    "agreement_status": "agreed",
                    "drafter": {
                        "status": "ok",
                        "model_id": kw["drafter_slot_id"],
                        "upstream_model": (ovr or {}).get("upstream_model"),
                        "latency_ms": 50,
                        "input_tokens": 10,
                        "output_tokens": 10,
                    },
                    "mismatch_checker": {
                        "status": "ok",
                        "model_id": kw["checker_slot_id"],
                        "parsed_json": {
                            "verdict": "approved",
                            "mismatches": [],
                            "unverified_claims": [],
                            "scope_violations": [],
                            "blocking_gate_ids": [],
                            "confidence": 0.95,
                            "plain_english_summary": "Aligned.",
                        },
                    },
                    "gates": {"passed": True},
                    "metrics": {"total_latency_ms": 50},
                    "rl_trajectory_record": {"reward_signal": 1.0},
                }

            run_eval_sweep(
                scope="cloud",
                models_catalog=models,
                secrets_catalog={"adapters": [{"id": "local_env", "status": "active"}]},
                doctor_runner=fake_doctor,
                gate_loop_runner=fake_loop,
                explore_discovered=True,
                explore_split="50/50/0",
                explore_max_candidates=2,
                explore_max_per_provider=1,
                provider_cache_path=cache,
                explore_state_path=state,
                quota_state={},
            )
            self.assertTrue(seen_overrides)
            for ovr in seen_overrides:
                assert ovr is not None
                self.assertLessEqual(
                    int(ovr["max_output_tokens"]), DEFAULT_EXPLORE_MAX_OUTPUT_TOKENS
                )


class TriagePublishFailureSurfacingTests(unittest.TestCase):
    """Verify exact failing git/pre-commit/push/gh step and redacted stderr tail surface."""

    def _run_failing_publish(self, fail_cmd: tuple[str, str], stderr: str) -> dict[str, Any]:
        def fake_run(argv: Any, _cwd: Path) -> tuple[int, str, str]:
            cmd = tuple(argv)
            if cmd[:2] == ("git", "status"):
                return 0, "", ""
            if cmd[:2] == ("git", "rev-parse"):
                return 0, "main\n", ""
            if cmd[:2] == ("gh", "--version"):
                return 0, "gh version 2\n", ""
            if cmd[:2] == ("git", "diff"):
                return 0, '+  "skill_id": "hopper-affirmative-digest"\n', ""
            if cmd[:2] == fail_cmd:
                return 1, "", stderr
            return 0, "", ""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = root / "triage_ledger.json"
            ledger.write_text('{"version": 1, "items": {}}\n', encoding="utf-8")
            job = PublishJob(
                workspace=root,
                batch={"skills": [{"skill_id": "hopper-affirmative-digest"}]},
                rows=[
                    {
                        "title": "Catalog idea",
                        "bucket": "mprovenai_catalog",
                        "content_hash": "abc",
                    }
                ],
                run_id="run-fail",
                ledger_path=ledger,
                hooks=PublishHooks(
                    run_command=fake_run,
                    apply_batch=lambda _b, _w: {
                        "status": "applied",
                        "accepted_ids": ["hopper-affirmative-digest"],
                    },
                    export_contract=lambda w: w / "docs" / "INGESTION_CONTRACT.md",
                    run_gates=lambda _w: (0, "PASS"),
                    pre_pr_check=lambda _w: (0, "OK"),
                    clock=lambda: datetime(2026, 12, 21, 1, 0, tzinfo=UTC),
                ),
                notice=lambda _m: None,
                environ={},
            )
            return publish_approved_batch(job)

    def test_surfaces_precommit_push_and_pr_create_errors_with_redaction(self) -> None:
        raw_secret = "".join(["ghp_", "Z" * 36])
        pre_rep = self._run_failing_publish(
            ("git", "commit"),
            f"pre-commit hook ruff-check failed with token {raw_secret}",
        )
        self.assertEqual(pre_rep["failed_step"], "pre-commit")
        self.assertIn("pre-commit", pre_rep["summary"])
        self.assertIn("ruff-check failed", pre_rep["publish_error_tail"])
        self.assertNotIn(raw_secret, pre_rep["publish_error_tail"])
        summary_card = format_triage_summary(pre_rep)
        self.assertIn("Failed step: pre-commit", summary_card)
        self.assertIn("Publish error:", summary_card)

        push_rep = self._run_failing_publish(
            ("git", "push"), "fatal: remote rejected branch protected"
        )
        self.assertEqual(push_rep["failed_step"], "git push")
        self.assertIn("git push", push_rep["summary"])
        self.assertIn("remote rejected", push_rep["summary"])

        pr_rep = self._run_failing_publish(("gh", "pr"), "GraphQL: pull request already exists")
        self.assertEqual(pr_rep["failed_step"], "gh pr create")
        self.assertIn("gh pr create", pr_rep["summary"])
        self.assertIn("already exists", pr_rep["summary"])


if __name__ == "__main__":
    unittest.main()
