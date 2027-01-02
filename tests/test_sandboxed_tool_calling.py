"""Audit-contract prompts, quota cards, sandboxed tools, and claim grounding."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from adapters.dogfood_parts.claim_verification import verify_execution_claims
from adapters.dogfood_parts.loop import run_dogfood_builder_loop
from adapters.eval_parts.benchmarks.benchmarks import (
    benchmark_sweep_cases,
    grade_benchmark_response,
    load_eval_benchmarks,
)
from adapters.model_check_parts.prompt_assembly import drafter_audit_system
from adapters.quota_parts.state import bucket_matches_summary, current_catalog_bucket_keys
from adapters.sandbox_parts.dispatch import dispatch_catalog_tool

from mprovenAI.harness.runtime_policy import select_next_roadmap_slice
from mprovenAI.harness.validate import load_schema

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


def _receipt() -> dict:
    return {
        "passed": True,
        "status": "passed",
        "checks": {
            "gates": {"status": "ok", "returncode": 0},
            "unittest": {"status": "ok", "returncode": 0},
        },
    }


def _agreed(*_args: object, **_kwargs: object) -> dict:
    return {"status": "ok", "agreement_status": "agreed", "gates": {"passed": True}}


class AuditContractPromptTests(unittest.TestCase):
    def test_assembled_prompt_matches_strict_grader_contract(self) -> None:
        catalog = load_eval_benchmarks()
        case = next(
            item
            for item in benchmark_sweep_cases(catalog)
            if item["case_id"] == "audit_verdict_contract"
        )
        prompt = str(case["prompt"])
        schema = load_schema(Path("catalogs/schemas/audit_verdict.json"))
        for key in schema["required"]:
            self.assertIn(key, prompt)
        for token in schema["properties"]["verdict"]["enum"]:
            self.assertIn(token, prompt)
        self.assertIn("JSON boolean", prompt)
        self.assertIn("JSON arrays of strings", prompt)
        self.assertIn("Required keys only", prompt)
        system = drafter_audit_system(prompt)
        self.assertIsNotNone(system)
        assert system is not None
        self.assertNotIn("step_decision", system)
        self.assertIsNone(drafter_audit_system("Emit a compact function."))
        self.assertTrue(grade_benchmark_response(case, json.dumps(_VERDICT))["passed"])
        extra = {**_VERDICT, "phase_delta": "INIT"}
        self.assertFalse(grade_benchmark_response(case, json.dumps(extra))["passed"])
        lowered = prompt.lower()
        for token in ("groq", "nvidia", "openai", "gemini", "ollama"):
            self.assertNotIn(token, lowered)


class QuotaCardTests(unittest.TestCase):
    def test_expired_orphan_bucket_stays_off_the_summary(self) -> None:
        catalog_key = sorted(current_catalog_bucket_keys())[0]
        orphan = {
            "bucket_key": "google_gemini|generativelanguage.googleapis.com|legacy",
            "cooldown_seconds": 0.0,
            "pressure_count": 4,
        }
        cooling = {"bucket_key": "legacy-hot", "cooldown_seconds": 2, "pressure_count": 0}
        current = {"bucket_key": catalog_key, "cooldown_seconds": 0, "pressure_count": 0}
        keys = {catalog_key}
        self.assertFalse(bucket_matches_summary(orphan, keys))
        self.assertTrue(bucket_matches_summary(cooling, keys))
        self.assertTrue(bucket_matches_summary(current, keys))


class SandboxDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        (self.root / "app.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
        (self.root / "note.txt").write_text("person@example.com\n", encoding="utf-8")

    def test_read_search_confinement_and_untrusted_wrapping(self) -> None:
        read = dispatch_catalog_tool("mcp-workspace-reader", {"relative_path": "app.py"}, self.root)
        self.assertEqual(read["status"], "ok")
        self.assertEqual(read["paths"], ["app.py"])
        self.assertIn("helper", read["symbols"])
        self.assertIn("<<<UNTRUSTED_DATA", read["wrapped_output"])
        secret = dispatch_catalog_tool(
            "mcp-workspace-reader", {"relative_path": "note.txt"}, self.root
        )
        self.assertNotIn("person@example.com", secret["wrapped_output"])
        self.assertIn("[REDACTED_PII]", secret["wrapped_output"])
        found = dispatch_catalog_tool("workspace-text-search", {"query": "helper"}, self.root)
        self.assertEqual(found["status"], "ok")
        self.assertIn("app.py", found["paths"])
        self.assertIn("<<<UNTRUSTED_DATA", found["wrapped_output"])
        git_dir = self.root / ".git"
        git_dir.mkdir()
        (git_dir / "config").write_text("git-config-body", encoding="utf-8")
        blocked_git = dispatch_catalog_tool(
            "mcp-workspace-reader", {"relative_path": ".git/config"}, self.root
        )
        self.assertEqual(blocked_git["status"], "blocked")
        self.assertNotIn("git-config-body", json.dumps(blocked_git))
        escaped = dispatch_catalog_tool(
            "mcp-workspace-reader", {"relative_path": "../outside.txt"}, self.root
        )
        self.assertEqual(escaped["status"], "blocked")
        planned = dispatch_catalog_tool("keycloak", {"relative_path": "app.py"}, self.root)
        self.assertEqual(planned["status"], "blocked")
        self.assertIn("planned", planned["violations"][0])

    def test_symlink_reads_stay_closed(self) -> None:
        link = self.root / "link.py"
        try:
            link.symlink_to(self.root / "app.py")
        except OSError as exc:
            self.skipTest(f"symlink creation unavailable: {exc}")
        receipt = dispatch_catalog_tool(
            "mcp-workspace-reader", {"relative_path": "link.py"}, self.root
        )
        self.assertEqual(receipt["status"], "blocked")
        self.assertNotIn("helper", json.dumps(receipt))


class ToolClaimGroundingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        (self.root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

    def test_multi_step_receipts_ground_reads_and_search(self) -> None:
        result = run_dogfood_builder_loop(
            "Add helper.",
            self.root,
            drafter_callback=lambda _ctx: {
                "plan": (
                    "Modified app.py. Read file app.py. Searched for VALUE. "
                    "Added function helper in app.py. Unit tests passed. "
                    "Deterministic gates passed."
                ),
                "patches": [{"path": "app.py", "content": "def helper():\n    return 1\n"}],
                "tool_calls": [
                    {"tool_id": "mcp-workspace-reader", "arguments": {"relative_path": "app.py"}},
                    {"tool_id": "workspace-text-search", "arguments": {"query": "VALUE"}},
                ],
            },
            max_retries=0,
            verification_runner=lambda *_a, **_k: _receipt(),
            checker_loop_runner=_agreed,
        )
        self.assertEqual(result["status"], "ready_for_approval")
        self.assertEqual(result["unverified_claims"], [])
        self.assertIn("def helper", (self.root / "app.py").read_text(encoding="utf-8"))

    def test_ungrounded_tool_read_rolls_back(self) -> None:
        result = run_dogfood_builder_loop(
            "Apply the claimed edit.",
            self.root,
            drafter_callback=lambda _ctx: {
                "plan": "Modified app.py. Read file missing.py. Unit tests passed.",
                "patches": [{"path": "app.py", "content": "VALUE = 2\n"}],
            },
            max_retries=0,
            verification_runner=lambda *_a, **_k: _receipt(),
            checker_loop_runner=_agreed,
        )
        self.assertEqual(result["status"], "blocked")
        self.assertTrue(result["rolled_back"])
        self.assertEqual((self.root / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")
        self.assertTrue(any(item["kind"] == "tool" for item in result["unverified_claims"]))
        direct = verify_execution_claims(
            self.root,
            {"plan": "Called tool mcp-workspace-reader. Verified symbol helper."},
            ["app.py"],
            _receipt(),
        )
        self.assertFalse(direct["passed"])
        self.assertGreaterEqual(len(direct["unverified_claims"]), 2)


class RoadmapArchiveTests(unittest.TestCase):
    def test_wave1_is_archived_and_sandboxed_slice_ranks_first(self) -> None:
        selected = select_next_roadmap_slice(Path("."), include_in_progress=True)
        planned = select_next_roadmap_slice(Path("."))
        self.assertEqual(selected["errors"], [])
        self.assertEqual(selected["selected_slice"]["status"], "planned")
        self.assertIn(
            selected["selected_slice"]["priority_tier"], {"immediate", "near_term", "later"}
        )
        self.assertEqual(
            planned["selected_slice"]["slice_id"],
            selected["selected_slice"]["slice_id"],
        )


if __name__ == "__main__":
    unittest.main()
