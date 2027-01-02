"""Unit tests for dynamic local discovery, diagnostics, and hopper publish cleanup."""

from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib import error as urllib_error

from adapters.cli import build_unified_cli_parser
from adapters.contracts import AdapterTransportError
from adapters.eval_parts.benchmarks.benchmarks import attach_benchmark_grade
from adapters.eval_parts.execution.runner import discover_sweep_slots, run_eval_sweep
from adapters.eval_parts.faults.quarantine import is_dead_model_error, is_transient_error
from adapters.eval_parts.scoring.digest import (
    build_routing_feedback_snapshot,
    summarize_sweep_results,
)
from adapters.eval_parts.scoring.metrics import extract_run_metric
from adapters.eval_parts.scoring.scoreboard import format_actionable_scoreboard
from adapters.model_check_parts.reports import format_doctor_summary
from adapters.model_check_parts.runner import run_model_check
from adapters.onboarding_parts.discovery import discover_local_runtime_models, run_runtime_doctor
from adapters.transport import HttpTransportResponse, urllib_http_get_probe, urllib_http_transport
from adapters.triage_parts.gdoc_cleanup import build_cleanup_requests, remove_published_hopper_cards
from adapters.triage_parts.gdoc_reader import document_plain_text, items_from_hopper_text
from adapters.triage_parts.publish import PublishHooks, PublishJob, publish_approved_batch
from adapters.triage_parts.summary import format_triage_summary
from adapters.triage_parts.text_split import split_markdown

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.gates import negative_framing_detector

_SEC = {"adapters": [{"id": "local_env", "status": "active", "preference_rank": 1}]}
_SKILL = {
    "skill_id": "hopper-cleanup-test-skill",
    "description": "Confirm post-publish hopper cleanup keeps pending cards intact.",
    "file_path": None,
    "is_core": False,
    "purpose": "Verify hopper cleanup removes only published catalog cards.",
    "context_requirements": ["Read only the projected hopper card."],
    "exit_condition": "Published catalog cards leave the hopper cleanly.",
    "applies_to_harnesses": ["dev"],
    "status": "planned",
    "version": "0.1.0",
    "steps": ["triage"],
}


def _heading(start: int, end: int, title: str, style: str = "HEADING_2") -> dict[str, Any]:
    return {
        "startIndex": start,
        "endIndex": end,
        "paragraph": {
            "paragraphStyle": {"namedStyleType": style},
            "elements": [{"textRun": {"content": f"{title}\n"}}],
        },
    }


def _body(start: int, end: int, text: str) -> dict[str, Any]:
    return {
        "startIndex": start,
        "endIndex": end,
        "paragraph": {"elements": [{"textRun": {"content": text}}]},
    }


class _MockDocs:
    def __init__(self, document: dict[str, Any]) -> None:
        self.document = document
        self.updates: list[dict[str, Any]] = []

    def fetch_document(self, _document_id: str) -> dict[str, Any]:
        return self.document

    def apply_update(self, _document_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self.updates.append(body)
        return {}


def _git_script(argv: Any, _cwd: Path) -> tuple[int, str, str]:
    cmd = tuple(argv)
    if cmd[:2] == ("git", "status"):
        return 0, "", ""
    if cmd[:2] == ("git", "rev-parse"):
        return 0, "main\n", ""
    if cmd[:2] == ("gh", "--version"):
        return 0, "gh version 2\n", ""
    if cmd[:2] == ("gh", "pr"):
        return 0, "https://github.com/markprovenzano/mprovenAI/pull/131\n", ""
    return 0, "", ""


class EndpointUnreachableVsQuarantineTests(unittest.TestCase):
    """(a) endpoint_unreachable stays transient and off dead-model quarantine."""

    def test_winerror_connection_refused_and_unreachable_probe_never_quarantine(self) -> None:
        with (
            patch(
                "adapters.transport.urllib_request.urlopen",
                side_effect=urllib_error.URLError(
                    ConnectionRefusedError("[WinError 10061] No connection could be made")
                ),
            ),
            self.assertRaises(AdapterTransportError) as post_err,
        ):
            urllib_http_transport("http://localhost:11434/v1/chat/completions", {}, b"{}", 3)
        self.assertEqual(post_err.exception.failure_id, "endpoint_unreachable")
        self.assertTrue(post_err.exception.retryable)

        with (
            patch(
                "adapters.transport.urllib_request.urlopen",
                side_effect=urllib_error.URLError(ConnectionRefusedError("WinError 10061")),
            ),
            self.assertRaises(AdapterTransportError) as probe_err,
        ):
            urllib_http_get_probe("http://localhost:11434/v1/models", {}, 3)
        self.assertEqual(probe_err.exception.failure_id, "endpoint_unreachable")

        offline_part = {
            "model_id": "local_ollama_qwen3_8_27b",
            "status": "error",
            "error": {
                "status_code": None,
                "failure_id": "endpoint_unreachable",
                "detail": "[WinError 10061] ConnectionRefusedError",
            },
        }
        legacy_offline_part = {
            "model_id": "local_ollama_qwen3_8_27b",
            "status": "error",
            "error": {
                "status_code": None,
                "failure_id": "model_unavailable",
                "detail": "[WinError 10061] actively refused",
            },
        }
        dead_404_part = {
            "model_id": "cloud_dead_slot",
            "status": "error",
            "error": {
                "status_code": 404,
                "failure_id": "model_unavailable",
                "detail": "model not found",
            },
        }
        self.assertTrue(is_transient_error(offline_part))
        self.assertFalse(is_dead_model_error(offline_part))
        self.assertTrue(is_transient_error(legacy_offline_part))
        self.assertFalse(is_dead_model_error(legacy_offline_part))
        self.assertTrue(is_dead_model_error(dead_404_part))
        self.assertFalse(is_transient_error(dead_404_part))

        base_job = {
            "pass_index": 1,
            "tested_role": "drafter",
            "checker_slot_id": "cloud_ok",
            "case": {"case_id": "c1"},
        }
        m_offline = extract_run_metric(
            {**base_job, "slot_id": "local_ollama_qwen3_8_27b"},
            {
                "status": "blocked",
                "agreement_status": "blocked",
                "drafter": offline_part,
                "mismatch_checker": None,
                "gates": {"passed": True, "failure_ids": []},
                "rl_trajectory_record": {"reward_signal": -1.0},
            },
        )
        m_dead = extract_run_metric(
            {**base_job, "slot_id": "cloud_dead_slot"},
            {
                "status": "blocked",
                "agreement_status": "blocked",
                "drafter": dead_404_part,
                "mismatch_checker": None,
                "gates": {"passed": True, "failure_ids": []},
                "rl_trajectory_record": {"reward_signal": -1.0},
            },
        )
        self.assertEqual(m_offline["failure_reason"], "connection_refused")
        self.assertFalse(m_offline["dead_model"])
        self.assertTrue(m_offline["transient_error"])
        self.assertEqual(m_dead["failure_reason"], "http_404_not_found")
        self.assertTrue(m_dead["dead_model"])

        fb = build_routing_feedback_snapshot(summarize_sweep_results([m_offline, m_dead]))
        self.assertNotIn("local_ollama_qwen3_8_27b", fb["quarantined_slots"])
        self.assertIn("cloud_dead_slot", fb["quarantined_slots"])
        self.assertFalse(fb["slot_outcomes"]["local_ollama_qwen3_8_27b"]["quarantined"])
        self.assertTrue(fb["slot_outcomes"]["cloud_dead_slot"]["quarantined"])


class DynamicLocalDiscoveryAndDeduplicationTests(unittest.TestCase):
    """(b) Cataloged local endpoint discovery sharing and (endpoint, model) deduplication."""

    def test_dynamic_catalog_probe_discovers_8080_and_shares_across_doctor_check_and_sweep(
        self,
    ) -> None:
        models_cat, m_err = load_catalog_payload(Path("catalogs/models.json"))
        profiles_cat, p_err = load_catalog_payload(Path("catalogs/onboarding_profiles.json"))
        self.assertIsNone(m_err)
        self.assertIsNone(p_err)
        assert models_cat is not None and profiles_cat is not None

        probed_urls: list[str] = []

        synth_model = "synth-local-model"
        synth_latest = f"{synth_model}:latest"

        def probe_8080(url: str, _h: Mapping[str, str], _t: int) -> HttpTransportResponse:
            probed_urls.append(url)
            if ":8080/" in url:
                return HttpTransportResponse(
                    200, json.dumps({"data": [{"id": synth_latest}]}), {}, latency_ms=4
                )
            raise ConnectionRefusedError("[WinError 10061] refused")

        env = {"MPROVENAI_LOCAL_MODEL": synth_model, "MPROVENAI_LOCAL_ENDPOINT": ""}
        disc = discover_local_runtime_models(
            models_cat,
            onboarding_profiles=profiles_cat,
            probe_transport=probe_8080,
            env_getter=env.get,
        )
        self.assertTrue(any(":11434/" in u for u in probed_urls))
        self.assertTrue(any(":8080/" in u for u in probed_urls))
        self.assertEqual(
            disc["resolved_local_endpoints"]["local_ollama_qwen3_8_27b"], "http://localhost:8080/v1"
        )
        self.assertEqual(disc["resolved_local_models"]["local_ollama_qwen3_8_27b"], synth_latest)

        doc = run_runtime_doctor(
            models_cat,
            secrets_catalog=_SEC,
            onboarding_profiles=profiles_cat,
            probe_transport=probe_8080,
            env_getter=env.get,
        )
        self.assertEqual(
            doc["resolved_local_endpoints"]["local_ollama_qwen3_8_27b"], "http://localhost:8080/v1"
        )
        self.assertEqual(doc["resolved_local_models"]["local_ollama_qwen3_8_27b"], synth_latest)

        called_post_urls: list[str] = []
        called_models: list[str] = []

        def fake_post(
            url: str, _h: Mapping[str, str], body: bytes, _t: int
        ) -> HttpTransportResponse:
            called_post_urls.append(url)
            called_models.append(str(json.loads(body.decode("utf-8")).get("model")))
            return HttpTransportResponse(
                200,
                json.dumps({"choices": [{"message": {"content": '{"status":"ok"}'}}]}),
                {},
                latency_ms=6,
            )

        with patch.dict("os.environ", env, clear=False):
            chk = run_model_check(
                "local_ollama_qwen3_8_27b",
                "Reply cleanly.",
                models_catalog=models_cat,
                secrets_catalog=_SEC,
                onboarding_profiles=profiles_cat,
                probe_first=True,
                probe_transport=probe_8080,
                http_transport=fake_post,
            )
        self.assertEqual(chk["status"], "ok", chk)
        self.assertTrue(called_post_urls[0].startswith("http://localhost:8080/v1"))
        self.assertEqual(called_models[0], synth_latest)

    def test_eval_sweep_deduplicates_local_aliases_preferring_local_gpu_default(self) -> None:
        models_cat, _ = load_catalog_payload(Path("catalogs/models.json"))
        profiles_cat, _ = load_catalog_payload(Path("catalogs/onboarding_profiles.json"))
        assert models_cat is not None and profiles_cat is not None
        synth_model = "synth-local-model"
        synth_latest = f"{synth_model}:latest"

        def probe_all(url: str, _h: Mapping[str, str], _t: int) -> HttpTransportResponse:
            if ":8080/" in url:
                return HttpTransportResponse(
                    200, json.dumps({"data": [{"id": synth_latest}]}), {}, latency_ms=3
                )
            raise ConnectionRefusedError("refused")

        env = {
            "MPROVENAI_LOCAL_ENDPOINT": "http://localhost:8080/v1",
            "MPROVENAI_LOCAL_MODEL": synth_model,
        }
        disc = discover_sweep_slots(
            "local",
            models_catalog=models_cat,
            secrets_catalog=_SEC,
            onboarding_profiles=profiles_cat,
            probe_transport=probe_all,
            env_getter=env.get,
        )
        self.assertEqual(disc["selected_slots"], ["local_ollama_qwen3_8_27b"])
        dup_ids = {row["slot_id"] for row in disc["skipped_duplicate_aliases"]}
        self.assertIn("local_vllm_high_throughput", dup_ids)
        self.assertIn("local_openai_compatible_workstation", dup_ids)
        self.assertTrue(
            all(
                row["kept_slot_id"] == "local_ollama_qwen3_8_27b"
                for row in disc["skipped_duplicate_aliases"]
            )
        )

        seen_slots: list[str] = []

        def fake_loop(_p: str, _i: str, **kw: Any) -> dict[str, Any]:
            seen_slots.append(str(kw["drafter_slot_id"]))
            return {
                "status": "ok",
                "agreement_status": "agreed",
                "drafter": {
                    "model_id": kw["drafter_slot_id"],
                    "upstream_model": (kw.get("drafter_overrides") or {}).get("upstream_model"),
                    "status": "ok",
                    "output_text": '{"status":"ok"}',
                    "latency_ms": 15,
                    "input_tokens": 20,
                    "output_tokens": 10,
                },
                "mismatch_checker": {
                    "model_id": kw["checker_slot_id"],
                    "status": "ok",
                    "parsed_json": {
                        "verdict": "approved",
                        "agreed": True,
                        "mismatches": [],
                        "unverified_claims": [],
                        "scope_violations": [],
                        "blocking_gate_ids": [],
                        "confidence": 0.95,
                        "plain_english_summary": "Aligned cleanly.",
                    },
                },
                "gates": {"passed": True, "failure_ids": []},
                "metrics": {"total_latency_ms": 15, "input_tokens": 20, "output_tokens": 10},
                "rl_trajectory_record": {"reward_signal": 1.0},
            }

        sweep = run_eval_sweep(
            scope="local",
            models_catalog=models_cat,
            secrets_catalog=_SEC,
            onboarding_profiles=profiles_cat,
            probe_transport=probe_all,
            env_getter=env.get,
            gate_loop_runner=fake_loop,
        )
        self.assertEqual(seen_slots, ["local_ollama_qwen3_8_27b"])
        self.assertTrue(sweep["skipped_duplicate_aliases"])
        card = format_actionable_scoreboard(sweep)
        self.assertIn(f"local_ollama_qwen3_8_27b ({synth_latest})", card)
        self.assertIn("Skipped duplicate local aliases:", card)


class ScoreboardNamingAndDoctorPausedDiagnosticsTests(unittest.TestCase):
    """(c) Scoreboard slot (model) naming, specific failure labels, and doctor --show-paused."""

    def test_scoreboard_displays_upstream_models_and_specific_failure_causes(self) -> None:
        base_job = {
            "pass_index": 1,
            "tested_role": "drafter",
            "checker_slot_id": "checker_ok",
            "case": {"case_id": "c1"},
        }
        verdict_ok = {
            "verdict": "approved",
            "agreed": True,
            "mismatches": [],
            "unverified_claims": [],
            "scope_violations": [],
            "blocking_gate_ids": [],
            "confidence": 0.95,
            "plain_english_summary": "Clean match.",
        }
        r_rubric = attach_benchmark_grade(
            extract_run_metric(
                {**base_job, "slot_id": "slot_rubric"},
                {
                    "status": "ok",
                    "agreement_status": "agreed",
                    "drafter": {
                        "model_id": "slot_rubric",
                        "upstream_model": "model-r",
                        "status": "ok",
                        "output_text": "wrong",
                        "latency_ms": 10,
                    },
                    "mismatch_checker": {"status": "ok", "parsed_json": verdict_ok},
                    "gates": {"passed": True, "failure_ids": []},
                    "rl_trajectory_record": {"reward_signal": 1.0},
                },
            ),
            {
                "case": {
                    "case_id": "b1",
                    "suite_id": "s1",
                    "rubric": {
                        "checks": [{"check_id": "exact_ok", "grader": "exact", "expect": "right"}]
                    },
                }
            },
            {"drafter": {"output_text": "wrong"}},
        )
        r_gate = extract_run_metric(
            {**base_job, "slot_id": "slot_gate"},
            {
                "status": "blocked",
                "agreement_status": "blocked",
                "drafter": {"model_id": "slot_gate", "upstream_model": "model-g", "status": "ok"},
                "mismatch_checker": {"status": "ok", "parsed_json": verdict_ok},
                "gates": {"passed": False, "failure_ids": ["negative_framing"]},
                "rl_trajectory_record": {"reward_signal": -1.0},
            },
        )
        r_verdict_block = extract_run_metric(
            {**base_job, "slot_id": "slot_rej"},
            {
                "status": "blocked",
                "agreement_status": "blocked",
                "drafter": {"model_id": "slot_rej", "upstream_model": "model-j", "status": "ok"},
                "mismatch_checker": {
                    "status": "ok",
                    "parsed_json": {
                        **verdict_ok,
                        "verdict": "blocked",
                        "agreed": False,
                        "blocking_gate_ids": ["structural_validator"],
                    },
                },
                "gates": {"passed": True, "failure_ids": []},
                "rl_trajectory_record": {"reward_signal": -1.0},
            },
        )
        r_402 = extract_run_metric(
            {**base_job, "slot_id": "slot_paid"},
            {
                "status": "blocked",
                "agreement_status": "blocked",
                "drafter": {
                    "model_id": "slot_paid",
                    "upstream_model": "model-paid",
                    "status": "error",
                    "error": {"status_code": 402, "failure_id": "billing_required"},
                },
                "mismatch_checker": None,
                "gates": {"passed": True, "failure_ids": []},
                "rl_trajectory_record": {"reward_signal": -1.0},
            },
        )
        r_404 = extract_run_metric(
            {**base_job, "slot_id": "slot_404"},
            {
                "status": "blocked",
                "agreement_status": "blocked",
                "drafter": {
                    "model_id": "slot_404",
                    "upstream_model": "model-404",
                    "status": "error",
                    "error": {
                        "status_code": 404,
                        "failure_id": "model_unavailable",
                        "detail": "model not found",
                    },
                },
                "mismatch_checker": None,
                "gates": {"passed": True, "failure_ids": []},
                "rl_trajectory_record": {"reward_signal": -1.0},
            },
        )

        self.assertEqual(r_rubric["failure_reason"], "rubric_failed")
        self.assertEqual(r_gate["failure_reason"], "negative_framing")
        self.assertEqual(r_verdict_block["failure_reason"], "gate_rejected")
        self.assertEqual(r_404["failure_reason"], "http_404_not_found")

        summary = summarize_sweep_results([r_rubric, r_gate, r_verdict_block, r_402, r_404])
        card = format_actionable_scoreboard({"summary": summary, "runs": [], "elapsed_ms": 50})
        self.assertIn("slot_rubric (model-r)", card)
        self.assertIn("slot_gate (model-g)", card)
        self.assertIn("slot_paid (model-paid)", card)
        self.assertIn("rubric_failed", card)
        self.assertIn("negative_framing", card)
        self.assertIn("gate_rejected", card)
        self.assertIn("http_402", card)
        self.assertIn("http_404", card)
        self.assertNotIn("  blocked\n", card)

    def test_doctor_show_paused_surfaces_recorded_routing_feedback_error(self) -> None:
        feedback = {
            "slot_outcomes": {
                "cloud_mistral_mistral_small_latest": {
                    "last_http_status": 402,
                    "last_error_reason": "HTTP 402 (billing_required)",
                    "failure_reason": "billing_required",
                },
                "cloud_google_gemini_3_8_flash": {
                    "last_http_status": 404,
                    "last_error_reason": "HTTP 404: model not found",
                    "failure_reason": "http_404",
                },
            }
        }
        report = {
            "status": "ready_cloud_only",
            "default_secret_backend": "bitwarden",
            "ready_local_slots": [],
            "discovered_local_models": [],
            "ready_cloud_slots": ["cloud_groq_openai_gpt_oss_120b"],
            "paused_slots": ["cloud_mistral_mistral_small_latest", "cloud_google_gemini_3_8_flash"],
            "paused_slot_details": [
                {
                    "model_id": "cloud_mistral_mistral_small_latest",
                    "upstream_model": "mistral-small-latest",
                    "status_reason": "billing_disabled",
                },
                {
                    "model_id": "cloud_google_gemini_3_8_flash",
                    "upstream_model": "synth-cloud-flash",
                    "status_reason": "deprecated_or_unavailable",
                },
            ],
            "slot_diagnostics": [],
            "next_steps": [],
        }
        expanded = format_doctor_summary(report, show_paused=True, routing_feedback=feedback)
        self.assertIn(
            "cloud_mistral_mistral_small_latest (mistral-small-latest) "
            "[billing_disabled; last observed: HTTP 402 (billing_required)]",
            expanded,
        )
        self.assertIn(
            "cloud_google_gemini_3_8_flash (synth-cloud-flash) "
            "[deprecated_or_unavailable; last observed: HTTP 404: model not found]",
            expanded,
        )
        self.assertEqual(negative_framing_detector(expanded), [])


class TriageGateFailureVisibilityAndHopperCleanupTests(unittest.TestCase):
    """(d) Triage gate-failure output, bare-title ignoring, and post-publish hopper cleanup."""

    def test_triage_publish_reports_exact_failing_gates_and_error_lines(self) -> None:
        gate_output = "\n".join(
            [
                "PASS negative_framing_detector (5 files)",
                "HIT catalog_normalization_gate: orphan model_id 'x'",
                "HIT domain_term_check: undefined bold term 'Foo'",
                "FAILURE_CONTEXT domain_term_check: failure_id=glossary_term_missing",
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = root / "triage_ledger.json"
            ledger.write_text('{"version": 1, "items": {}}\n', encoding="utf-8")
            job = PublishJob(
                workspace=root,
                batch={"skills": [_SKILL]},
                rows=[
                    {"title": "Published Card", "bucket": "mprovenai_catalog", "content_hash": "a"}
                ],
                run_id="run-gate-fail",
                ledger_path=ledger,
                hooks=PublishHooks(
                    run_command=_git_script,
                    apply_batch=lambda _b, _w: {"status": "applied"},
                    export_contract=lambda w: w / "docs" / "INGESTION_CONTRACT.md",
                    run_gates=lambda _w: (1, gate_output),
                    stamp_doc=lambda *_a: "stamped",
                    clock=lambda: datetime(2026, 12, 20, 14, 0, tzinfo=UTC),
                ),
                notice=lambda _m: None,
                environ={},
            )
            report = publish_approved_batch(job)
        self.assertEqual(report["publish_status"], "held")
        self.assertEqual(
            report["failing_gate_ids"], ["catalog_normalization_gate", "domain_term_check"]
        )
        self.assertTrue(
            any("catalog_normalization_gate" in ln for ln in report["gate_failure_lines"])
        )
        card = format_triage_summary(report)
        self.assertIn("Failing gates: catalog_normalization_gate, domain_term_check", card)
        self.assertIn("HIT domain_term_check: undefined bold term 'Foo'", card)

    def test_bare_title_only_headings_are_ignored_in_gdoc_and_markdown(self) -> None:
        doc = {
            "body": {
                "content": [
                    _heading(1, 25, "mprovenAI Idea Hopper", style="TITLE"),
                    _heading(25, 45, "Empty Section", style="HEADING_2"),
                    _heading(45, 70, "Real Card", style="HEADING_2"),
                    _body(70, 110, "Build a compact verification helper.\n"),
                ]
            }
        }
        plain = document_plain_text(doc)
        items = items_from_hopper_text(plain, "hopper-doc")
        self.assertEqual([item.title for item in items], ["Real Card"])
        self.assertEqual(split_markdown("# mprovenAI Idea Hopper\n", "hopper"), [])
        self.assertEqual(split_markdown("# Title\n\n## Bare Heading\n### Bare Sub\n", "hopper"), [])
        self.assertEqual(
            [
                t
                for t, _b in split_markdown("# Doc Title\n\n## Single Card\nCard body.\n", "hopper")
            ],
            ["Single Card"],
        )

    def test_post_publish_hopper_cleanup_removes_only_published_cards_and_honors_keep_flag(
        self,
    ) -> None:
        args = build_unified_cli_parser().parse_args(
            ["triage", "--from-gdoc", "--publish", "--keep-hopper-cards"]
        )
        self.assertTrue(args.keep_hopper_cards)

        doc = {
            "body": {
                "content": [
                    _heading(1, 25, "mprovenAI Idea Hopper", style="TITLE"),
                    _heading(25, 50, "Published Card", style="HEADING_2"),
                    _body(50, 95, "Catalog skill details.\n"),
                    _heading(95, 120, "Roadmap Card", style="HEADING_2"),
                    _body(120, 165, "Future roadmap slice.\n"),
                    _heading(165, 190, "Second Published", style="HEADING_2"),
                    _body(190, 230, "Second catalog entry.\n"),
                ]
            }
        }
        rows = [
            {"title": "Published Card", "bucket": "mprovenai_catalog", "content_hash": "a"},
            {"title": "Roadmap Card", "bucket": "mprovenai_roadmap", "content_hash": "b"},
            {"title": "Second Published", "bucket": "mprovenai_catalog", "content_hash": "c"},
        ]
        reqs = build_cleanup_requests(doc, rows)["requests"]
        ranges = [
            (
                r["deleteContentRange"]["range"]["startIndex"],
                r["deleteContentRange"]["range"]["endIndex"],
            )
            for r in reqs
        ]
        self.assertEqual(ranges, [(165, 229), (25, 95)])

        transport = _MockDocs(doc)
        notices: list[str] = []
        env = {
            "IDEA_HOPPER_DOC_ID": "doc-1",
            "GOOGLE_SERVICE_ACCOUNT_JSON": '{"client_email":"hopper@example.com"}',
        }
        res = remove_published_hopper_cards(
            env, Path("."), rows, notices.append, transport=transport
        )
        self.assertEqual(res, "removed")
        self.assertEqual(len(transport.updates), 1)
        self.assertIn("Removed 2 published card(s)", notices[0])

        cleaned_calls: list[int] = []

        def _fake_cleanup(*_a: Any) -> str:
            cleaned_calls.append(1)
            return "removed"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = root / "triage_ledger.json"
            ledger.write_text('{"version": 1, "items": {}}\n', encoding="utf-8")
            hooks = PublishHooks(
                run_command=_git_script,
                apply_batch=lambda _b, _w: {"status": "applied"},
                export_contract=lambda w: w / "docs" / "INGESTION_CONTRACT.md",
                run_gates=lambda _w: (0, "PASS"),
                stamp_doc=lambda *_a: "stamped",
                cleanup_doc=_fake_cleanup,
                clock=lambda: datetime(2026, 12, 20, 14, 5, tzinfo=UTC),
            )
            pub_clean = publish_approved_batch(
                PublishJob(
                    workspace=root,
                    batch={"skills": [_SKILL]},
                    rows=rows,
                    run_id="r1",
                    ledger_path=ledger,
                    hooks=hooks,
                    notice=lambda _m: None,
                    environ={},
                    keep_hopper_cards=False,
                )
            )
            pub_keep = publish_approved_batch(
                PublishJob(
                    workspace=root,
                    batch={"skills": [_SKILL]},
                    rows=rows,
                    run_id="r2",
                    ledger_path=ledger,
                    hooks=hooks,
                    notice=lambda _m: None,
                    environ={},
                    keep_hopper_cards=True,
                )
            )
        self.assertEqual(pub_clean["hopper_cleanup"], "removed")
        self.assertEqual(pub_keep["hopper_cleanup"], "kept")
        self.assertEqual(len(cleaned_calls), 1)


if __name__ == "__main__":
    unittest.main()
