"""Tests for env scrubbing, Hopper safety, cross-provider reviewers, and PR boundary."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.dogfood_parts.cli import format_dogfood_summary
from adapters.dogfood_parts.loop import run_dogfood_builder_loop
from adapters.ingest_parts.pipeline import ingest_candidate_batch
from adapters.model_check_parts.reviewer_routing import (
    aggregate_reviewer_verdicts,
    format_participants_lines,
    resolve_reviewer_policy,
    select_cross_provider_reviewers,
)
from adapters.promote import (
    PromotionRequest,
    generate_scorecard_diff,
    promote_dogfood_result_via_pr,
    promote_via_pr_boundary,
    render_scorecard_pr_body,
    validate_feature_branch_name,
)
from adapters.triage_parts.attribution import attribute_written_cards
from adapters.triage_parts.draft import stage_catalog_batch
from adapters.triage_parts.gdoc_cleanup import build_cleanup_requests
from adapters.triage_parts.items import make_item
from adapters.triage_parts.publish import PublishHooks, PublishJob, publish_approved_batch
from adapters.triage_parts.publish_git import summarize_rows
from adapters.triage_parts.summary import format_triage_summary
from scripts import block_direct_main_push, quiet_checks

from mprovenAI.harness.catalog_hygiene import load_catalog_payload


def _synthetic_models() -> dict[str, Any]:
    """Three distinct providers plus one shared-pool sibling for reviewer routing tests."""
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
        "timeout_seconds": 60,
        "fallback_chain": [],
        "status": "active",
    }
    return {
        "models": [
            {
                **base,
                "model_id": "slot_prov_a_primary",
                "provider": "provider_alpha",
                "endpoint_url": "https://alpha.invalid/v1",
                "upstream_model": "alpha-1",
                "quota_pool_key": "alpha:shared",
            },
            {
                **base,
                "model_id": "slot_prov_a_sibling",
                "provider": "provider_alpha",
                "endpoint_url": "https://alpha.invalid/v1",
                "upstream_model": "alpha-2",
                "quota_pool_key": "alpha:shared",
            },
            {
                **base,
                "model_id": "slot_prov_b",
                "provider": "provider_beta",
                "endpoint_url": "https://beta.invalid/v1",
                "upstream_model": "beta-1",
                "quota_pool_key": "beta:shared",
            },
            {
                **base,
                "model_id": "slot_prov_c",
                "provider": "provider_gamma",
                "endpoint_url": "https://gamma.invalid/v1",
                "upstream_model": "gamma-1",
                "quota_pool_key": "gamma:shared",
            },
        ]
    }


def _heading(start: int, end: int, title: str) -> dict[str, Any]:
    return {
        "startIndex": start,
        "endIndex": end,
        "paragraph": {
            "paragraphStyle": {"namedStyleType": "HEADING_2"},
            "elements": [{"textRun": {"content": f"{title}\n"}}],
        },
    }


def _body(start: int, end: int, text: str) -> dict[str, Any]:
    return {
        "startIndex": start,
        "endIndex": end,
        "paragraph": {"elements": [{"textRun": {"content": text}}]},
    }


class EnvScrubbingTests(unittest.TestCase):
    """Verify quiet_checks scrubs live MPROVENAI_* env overrides for offline tests."""

    def test_quiet_checks_scrubs_mprovenai_env_overrides_case_insensitively(self) -> None:
        base_env = {
            "PATH": "C:\\Windows",
            "MPROVENAI_LOCAL_MODEL": "muse-glimmer-1.5:latest",
            "mprovenai_local_endpoint": "http://localhost:8080/v1",
            "MPROVENAI_SECRET_WORKSPACE_KEY": "synthetic",
            "KEEP_ME": "yes",
        }
        scrubbed = quiet_checks.scrub_live_env_overrides(base_env)
        self.assertNotIn("MPROVENAI_LOCAL_MODEL", scrubbed)
        self.assertNotIn("mprovenai_local_endpoint", scrubbed)
        self.assertNotIn("MPROVENAI_SECRET_WORKSPACE_KEY", scrubbed)
        self.assertEqual(scrubbed["KEEP_ME"], "yes")

        seen_envs: dict[str, dict[str, str]] = {}

        def fake_runner(
            argv: Sequence[str], _cwd: Path, env: Mapping[str, str]
        ) -> subprocess.CompletedProcess[str]:
            key = "tests" if "unittest" in argv else "gates"
            seen_envs[key] = dict(env)
            return subprocess.CompletedProcess(list(argv), 0, "PASS g1\n", "Ran 1 test in 0.01s\n")

        specs = quiet_checks.build_check_specs(
            "python", selected=("gates", "tests"), test_targets=("t",)
        )
        env = quiet_checks.build_check_env(Path("."), base_env=base_env)
        for spec in specs:
            out = quiet_checks.run_check(spec, cwd=Path("."), env=env, runner=fake_runner)
            self.assertTrue(out.passed)
        self.assertNotIn("MPROVENAI_LOCAL_MODEL", seen_envs["tests"])
        self.assertNotIn("mprovenai_local_endpoint", seen_envs["tests"])
        self.assertEqual(seen_envs["tests"]["PYTHONUTF8"], "1")


class HopperToolIngestionAndCleanupSafetyTests(unittest.TestCase):
    """Verify tool normalization, omitted-card repair, diff-guarded cleanup, and pre-PR check."""

    def test_tool_normalization_fills_safe_planned_defaults_and_preserves_mcp_guard(self) -> None:
        minimal_tools = {
            "tools": [
                {
                    "tool_id": "synth-extract-alpha",
                    "category": "structured_extraction",
                    "adapter_type": "library",
                    "status": "planned",
                    "description": "Extracts structured JSON records from source documents.",
                },
                {
                    "tool_id": "synth-graph-beta",
                    "category": "knowledge_graph",
                    "adapter_type": "cli",
                    "status": "planned",
                    "description": "Maintains local-first markdown knowledge graphs for workflows.",
                },
            ]
        }
        report = ingest_candidate_batch(minimal_tools, source="manual", apply=False)
        self.assertEqual(report["status"], "validated", report)
        self.assertEqual(report["accepted_ids"], ["synth-extract-alpha", "synth-graph-beta"])

        broken_mcp = {
            "tools": [
                {
                    "tool_id": "synth-missing-mcp-server",
                    "category": "workspace",
                    "adapter_type": "mcp_server",
                    "mcp_server": None,
                    "status": "planned",
                    "description": "MCP tool omitting required server binding.",
                }
            ]
        }
        self.assertEqual(ingest_candidate_batch(broken_mcp, apply=False)["status"], "blocked")

    def test_draft_repairs_omitted_ideas_and_cleanup_keeps_unwritten_cards_in_hopper(self) -> None:
        items = [
            make_item(
                source_type="gdoc",
                source_ref="doc#1",
                title="Alpha Structured Extractor (src-alpha-extractor)",
                raw_text="Structured extraction library.",
            ),
            make_item(
                source_type="gdoc",
                source_ref="doc#2",
                title="Gamma Interactive Diagrams Skill (src-gamma-diagrams)",
                raw_text="Converts plans into HTML diagrams.",
            ),
            make_item(
                source_type="gdoc",
                source_ref="doc#3",
                title="Beta Markdown Knowledge Protocol (src-beta-graph)",
                raw_text="Local markdown knowledge protocol.",
            ),
        ]
        skill_entry = {
            "skill_id": "synth-gamma-diagrams",
            "description": "Converts repository plans into standalone interactive HTML diagrams.",
            "file_path": None,
            "is_core": False,
            "purpose": "Generate visual architecture maps from plans.",
            "context_requirements": ["Read only the projected plan slice."],
            "exit_condition": "Interactive HTML diagram validates cleanly.",
            "applies_to_harnesses": ["dev"],
            "status": "planned",
            "version": "0.1.0",
            "steps": ["review"],
        }
        tool_entries = [
            {
                "tool_id": "synth-alpha-extractor",
                "category": "structured_extraction",
                "adapter_type": "python_library",
                "status": "planned",
                "description": "Extracts structured records from source documents cleanly.",
            },
            {
                "tool_id": "synth-beta-graph",
                "category": "knowledge_graph",
                "adapter_type": "cli",
                "status": "planned",
                "description": "Maintains local-first markdown knowledge graphs for workflows.",
            },
        ]
        repair_prompts: list[str] = []

        def complete(_slot: str, prompt: str, stage: str) -> str:
            if stage == "draft":
                return json.dumps({"skills": [skill_entry]})
            if stage == "repair":
                repair_prompts.append(prompt)
                return json.dumps({"skills": [skill_entry], "tools": tool_entries})
            return json.dumps(
                {
                    "verdict": "approved",
                    "checklist_evidence": [
                        {
                            "check_id": "contradiction_scan",
                            "status": "pass",
                            "entry_id": "synth-gamma-diagrams",
                            "evidence": "Verified clean slugs, safe defaults, and concrete exit.",
                        }
                    ],
                    "defects": [],
                    "plain_english_summary": "Batch aligned.",
                }
            )

        staged = stage_catalog_batch(
            items,
            ("slot_a", "slot_b"),
            complete,
            Path("."),
            ("existing", "## Envelope"),
            provider_by_slot={"slot_a": "provider_alpha", "slot_b": "provider_beta"},
        )
        self.assertTrue(staged["staged"], staged)
        self.assertEqual(len(repair_prompts), 1)
        self.assertIn("Batch omitted 2 classified idea(s)", repair_prompts[0])
        self.assertIn("tools", staged["batch"])

        # PR-diff attribution: if only skill landed in diff, tools cards stay in Google Doc!
        rows = [
            {"title": items[0].title, "bucket": "mprovenai_catalog", "content_hash": "h1"},
            {"title": items[1].title, "bucket": "mprovenai_catalog", "content_hash": "h2"},
            {"title": items[2].title, "bucket": "mprovenai_catalog", "content_hash": "h3"},
        ]
        diff_only_skill = '+"skill_id": "synth-gamma-diagrams"\n'
        attr = attribute_written_cards(
            rows,
            {"skills": [skill_entry], "tools": tool_entries},
            accepted_ids=["synth-gamma-diagrams"],
            diff_text=diff_only_skill,
        )
        self.assertEqual(attr["written_titles"], [items[1].title])
        self.assertEqual(attr["omitted_titles"], [items[0].title, items[2].title])

        doc = {
            "body": {
                "content": [
                    _heading(1, 50, items[0].title),
                    _body(50, 90, "Extract alpha body.\n"),
                    _heading(90, 150, items[1].title),
                    _body(150, 190, "Diagram gamma body.\n"),
                    _heading(190, 260, items[2].title),
                    _body(260, 300, "Graph beta body.\n"),
                ]
            }
        }
        cleanup = build_cleanup_requests(doc, rows, written_titles=attr["written_titles"])
        self.assertEqual(len(cleanup["requests"]), 1)
        self.assertEqual(
            cleanup["requests"][0]["deleteContentRange"]["range"],
            {"startIndex": 90, "endIndex": 190},
        )

        pr_body = summarize_rows(
            rows, written_by_title=attr["matched_by_title"], participants=staged["participants"]
        )
        self.assertIn("Added: Gamma Interactive Diagrams Skill", pr_body)
        self.assertIn("Held (omitted from diff): Alpha Structured Extractor", pr_body)
        self.assertIn("## Review Panel", pr_body)
        self.assertIn("Drafter: slot_a (provider_alpha)", pr_body)
        self.assertIn("Reviewers: slot_b (provider_beta: approved)", pr_body)

    def test_pre_pr_check_failure_halts_publish_before_push(self) -> None:
        calls: list[tuple[str, ...]] = []

        def fake_git(argv: Sequence[str], _cwd: Path) -> tuple[int, str, str]:
            cmd = tuple(argv)
            calls.append(cmd)
            if cmd[:2] == ("git", "rev-parse"):
                return 0, "main\n", ""
            return 0, "", ""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = root / "ledger.json"
            ledger.write_text('{"version": 1, "items": {}}\n', encoding="utf-8")
            report = publish_approved_batch(
                PublishJob(
                    workspace=root,
                    batch={"skills": [{"skill_id": "s1"}]},
                    rows=[
                        {"title": "Skill One", "bucket": "mprovenai_catalog", "content_hash": "a"}
                    ],
                    run_id="r-pre",
                    ledger_path=ledger,
                    hooks=PublishHooks(
                        run_command=fake_git,
                        apply_batch=lambda _b, _w: {"status": "applied", "accepted_ids": ["s1"]},
                        export_contract=lambda w: w / "docs" / "INGESTION_CONTRACT.md",
                        run_gates=lambda _w: (0, "PASS"),
                        pre_pr_check=lambda _w: (1, "FAIL test_modular_catalog_ingestion"),
                        clock=lambda: datetime(2026, 12, 20, 20, 0, tzinfo=UTC),
                    ),
                    notice=lambda _m: None,
                    environ={},
                )
            )
        self.assertEqual(report["publish_status"], "held")
        self.assertIn("Pre-PR verification", report["summary"])
        self.assertFalse(any(cmd[:2] == ("git", "push") for cmd in calls))


class CrossProviderReviewerRoutingTests(unittest.TestCase):
    """Verify stakes-based cross-provider reviewer depth, headroom ranking, and visibility."""

    def test_stakes_depth_distinct_provider_headroom_and_disagreement_surfacing(self) -> None:
        low_pol = resolve_reviewer_policy("dev", stakes="low")
        med_pol = resolve_reviewer_policy("dev", stakes="medium")
        council_pol = resolve_reviewer_policy("council_review")
        self.assertEqual(low_pol["reviewer_count"], 1)
        self.assertGreaterEqual(med_pol["reviewer_count"], 2)
        self.assertEqual(council_pol["stakes"], "high")
        self.assertGreaterEqual(council_pol["reviewer_count"], 2)

        models = _synthetic_models()
        quota_state = {
            "pools": {
                "beta:shared": {"remaining_requests": 4, "pressure_count": 1, "cooldown_until": 0},
                "gamma:shared": {
                    "remaining_requests": 55,
                    "pressure_count": 0,
                    "cooldown_until": 0,
                },
            }
        }
        one = select_cross_provider_reviewers(
            drafter_slot_id="slot_prov_a_primary",
            models_catalog=models,
            quota_state=quota_state,
            count=1,
            now=100.0,
        )
        self.assertEqual(len(one), 1)
        self.assertEqual(one[0]["slot_id"], "slot_prov_c")
        self.assertNotEqual(one[0]["provider"], "provider_alpha")

        two = select_cross_provider_reviewers(
            drafter_slot_id="slot_prov_a_primary",
            models_catalog=models,
            quota_state=quota_state,
            count=2,
            now=100.0,
        )
        self.assertEqual(len(two), 2)
        self.assertEqual({r["provider"] for r in two}, {"provider_beta", "provider_gamma"})

        agg = aggregate_reviewer_verdicts(
            [
                {
                    "slot_id": "slot_prov_c",
                    "provider": "provider_gamma",
                    "verdict": "approved",
                    "summary": "ok",
                },
                {
                    "slot_id": "slot_prov_b",
                    "provider": "provider_beta",
                    "verdict": "changes_requested",
                    "summary": "gap",
                },
            ]
        )
        self.assertTrue(agg["disagreement_detected"])
        self.assertEqual(agg["agreement_status"], "disagreement_flagged")
        lines = "\n".join(
            format_participants_lines(
                {
                    "drafter": {"slot_id": "slot_prov_a_primary", "provider": "provider_alpha"},
                    "reviewers": agg["reviewers"],
                    "disagreement_detected": True,
                }
            )
        )
        self.assertIn("Drafter: slot_prov_a_primary (provider_alpha)", lines)
        self.assertIn("slot_prov_c (provider_gamma: approved)", lines)
        self.assertIn("slot_prov_b (provider_beta: changes_requested)", lines)
        self.assertIn("Reviewer disagreement:", lines)

    def test_dogfood_medium_stakes_runs_two_distinct_reviewers_and_surfaces_disagreement(
        self,
    ) -> None:
        models = _synthetic_models()
        seen_checkers: list[str] = []

        def fake_checker(_p: str, _d: str, **kw: Any) -> dict[str, Any]:
            cid = str(kw.get("checker_slot_id") or "")
            seen_checkers.append(cid)
            agreed = len(seen_checkers) == 1
            return {
                "status": "ok" if agreed else "disagreement_flagged",
                "agreement_status": "agreed" if agreed else "disagreement_flagged",
                "agreement_summary": "Aligned." if agreed else "Secondary reviewer found a gap.",
                "mismatch_checker": {
                    "model_id": cid,
                    "provider": "provider_gamma" if cid == "slot_prov_c" else "provider_beta",
                },
                "gates": {"passed": True},
                "routing": {"checker": {"model_id": cid}},
                "metrics": {},
            }

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "demo.txt").write_text("before\n", encoding="utf-8")
            result = run_dogfood_builder_loop(
                "Update demo.txt.",
                ws,
                stakes="medium",
                drafter_callback=lambda _c: {
                    "plan": "Update",
                    "drafter_slot_id": "slot_prov_a_primary",
                    "patches": [{"path": "demo.txt", "action": "write", "content": "after\n"}],
                },
                verification_runner=lambda *_a, **_k: {"passed": True, "summary": "ok"},
                checker_loop_runner=fake_checker,
                models_catalog=models,
            )
            self.assertEqual((ws / "demo.txt").read_text(encoding="utf-8"), "before\n")
        self.assertEqual(len(seen_checkers), 2)
        self.assertEqual(len(set(seen_checkers)), 2)
        self.assertNotIn("slot_prov_a_primary", seen_checkers)
        self.assertEqual(result["status"], "disagreement_flagged")
        self.assertTrue(result["rolled_back"])
        summary = format_dogfood_summary(result)
        self.assertIn("Drafter: slot_prov_a_primary (provider_alpha)", summary)
        self.assertIn("Reviewers:", summary)
        self.assertIn("Reviewer disagreement:", summary)
        triage_card = format_triage_summary(
            {"status": "completed", "participants": result["participants"]}
        )
        self.assertIn("Drafter: slot_prov_a_primary (provider_alpha)", triage_card)
        self.assertIn("Reviewers:", triage_card)


class PromoteViaPrBoundaryAndMainProtectionTests(unittest.TestCase):
    """Verify scorecard diff, PR-only promotion boundary, local pre-push main hook, and roadmap."""

    def test_scorecard_diff_holds_on_regression_and_opens_pr_on_feature_branch(self) -> None:
        baseline = {
            "suite_id": "schema_compliance",
            "pass_rate": 0.9,
            "median_latency_ms": 500.0,
            "latency_regression_ratio": 1.25,
            "case_results": [{"case_id": "c1", "slot_id": "s1", "passed": True, "latency_ms": 500}],
        }
        regressed_candidate = {
            "benchmark": {
                "suite_id": "schema_compliance",
                "pass_rate": 0.7,
                "median_latency_ms": 520.0,
                "case_results": [
                    {"case_id": "c1", "slot_id": "s1", "passed": False, "latency_ms": 520}
                ],
            },
            "summary": {"pareto_frontier": ["s1"]},
        }
        reg_diff = generate_scorecard_diff(regressed_candidate, baseline)
        self.assertEqual(reg_diff["status"], "regressed_hold")
        self.assertTrue(reg_diff["regressions"])
        held = promote_via_pr_boundary(PromotionRequest(scorecard_diff=reg_diff, dry_run=False))
        self.assertEqual(held["status"], "held")
        self.assertTrue(held["direct_main_push_blocked"])

        self.assertIsNotNone(validate_feature_branch_name("main"))
        self.assertIsNotNone(validate_feature_branch_name("refs/heads/main"))
        self.assertIsNone(validate_feature_branch_name("feat/eval-promotion"))

        improved_candidate = {
            "benchmark": {
                "suite_id": "schema_compliance",
                "pass_rate": 1.0,
                "median_latency_ms": 420.0,
                "case_results": [
                    {"case_id": "c1", "slot_id": "s1", "passed": True, "latency_ms": 420}
                ],
            },
            "summary": {"pareto_frontier": ["s1"]},
        }
        ok_diff = generate_scorecard_diff(improved_candidate, baseline)
        self.assertEqual(ok_diff["status"], "ready_for_pr")
        body = render_scorecard_pr_body(
            ok_diff,
            participants={
                "drafter": {"slot_id": "slot_prov_a_primary", "provider": "provider_alpha"},
                "reviewers": [
                    {"slot_id": "slot_prov_c", "provider": "provider_gamma", "verdict": "approved"}
                ],
            },
        )
        self.assertIn("## Eval Scorecard Diff", body)
        self.assertIn("Drafter: slot_prov_a_primary (provider_alpha)", body)
        self.assertIn("Human merge approval", body)

        git_calls: list[tuple[str, ...]] = []

        def fake_git(argv: Sequence[str], _cwd: Path) -> tuple[int, str, str]:
            cmd = tuple(argv)
            git_calls.append(cmd)
            if cmd[:2] == ("git", "rev-parse"):
                return 0, "main\n", ""
            if cmd[:2] == ("gh", "pr"):
                return 0, "https://github.com/markprovenzano/mprovenAI/pull/133\n", ""
            return 0, "", ""

        opened = promote_dogfood_result_via_pr(
            {
                "changed_files": ["demo.txt"],
                "participants": {"drafter": {"slot_id": "s1", "provider": "p1"}, "reviewers": []},
            },
            workspace_root=Path("."),
            task_prompt="Polish demo note",
            dry_run=False,
            run_command=fake_git,
            verify_runner=lambda _w: (0, "SUMMARY: 7/7 checks passed"),
        )
        self.assertEqual(opened["status"], "opened")
        self.assertEqual(opened["pr_url"], "https://github.com/markprovenzano/mprovenAI/pull/133")
        self.assertTrue(any(cmd[:3] == ("git", "checkout", "-b") for cmd in git_calls))
        self.assertFalse(any(cmd == ("git", "push", "-u", "origin", "main") for cmd in git_calls))

    def test_local_pre_push_hook_blocks_main_and_roadmap_archive_updated(self) -> None:
        self.assertEqual(
            block_direct_main_push.main(
                env={"PRE_COMMIT_TO_REF": "refs/heads/main"},
                stdin_lines=(),
                current_branch="feat/x",
            ),
            1,
        )
        self.assertEqual(
            block_direct_main_push.main(
                env={},
                stdin_lines=["refs/heads/main abc refs/heads/main def"],
                current_branch="main",
            ),
            1,
        )
        self.assertEqual(
            block_direct_main_push.main(
                env={"PRE_COMMIT_TO_REF": "refs/heads/feat/safe"},
                stdin_lines=(),
                current_branch="feat/safe",
            ),
            0,
        )
        cfg_text = Path(".pre-commit-config.yaml").read_text(encoding="utf-8")
        self.assertIn("block-direct-main-push", cfg_text)
        self.assertIn("stages: [pre-push]", cfg_text)

        completed, completed_err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        self.assertIsNone(completed_err)
        assert completed is not None
        by_id = {s["slice_id"]: s for s in completed["completed_slices"]}
        self.assertEqual(by_id["eval-budget-retry-halt-conditions"]["merged_commit"], "1248a65")
        self.assertIn("eval-promote-via-pr-boundary", by_id)


if __name__ == "__main__":
    unittest.main()
