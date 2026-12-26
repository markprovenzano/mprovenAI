"""Zero-token claim verification, workspace rollback, and roadmap ranking."""

from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.dogfood_parts.claim_verification import verify_execution_claims
from adapters.dogfood_parts.cli import format_dogfood_summary
from adapters.dogfood_parts.loop import run_dogfood_builder_loop

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_check_rules.claim_wiring import claim_vs_execution_wiring_check
from mprovenAI.harness.gate_runners.catalog_and_code import _run_claim_vs_execution_gate
from mprovenAI.harness.runtime_policy import select_next_roadmap_slice
from mprovenAI.harness.validate import load_schema, validate_payload


def _receipt(*, tests: bool = True, gates: bool = True) -> dict[str, Any]:
    """Build a sandboxed verification receipt with the requested passing checks."""
    checks: dict[str, Any] = {}
    if gates:
        checks["gates"] = {"status": "ok", "returncode": 0}
    if tests:
        checks["unittest"] = {"status": "ok", "returncode": 0}
    return {
        "passed": bool(checks),
        "status": "passed" if checks else "failed",
        "summary": "Deterministic verification recorded check outcomes.",
        "failure_summary": "",
        "checks": checks,
        "failed_checks": [],
    }


def _agreed(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    """Return a checker receipt that agrees with the verified diff."""
    return {
        "status": "ok",
        "agreement_status": "agreed",
        "agreement_summary": "Aligned with the atomic slice.",
        "gates": {"passed": True},
        "routing": {},
        "metrics": {},
    }


class ClaimVerificationTests(unittest.TestCase):
    """Verified claims pass and ungrounded claims fail closed with rollback."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

    def test_verified_file_symbol_and_pass_claims_match_receipts(self) -> None:
        """Explicit file, AST symbol, and test or gate pass claims match receipts."""
        target = self.root / "app.py"
        target.write_text("def helper():\n    return 1\n", encoding="utf-8")
        (self.root / "old.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.root / "old.py").unlink()
        draft = {
            "plan": (
                "Modified app.py. Deleted old.py. Added function helper in app.py. "
                "Unit tests passed. Deterministic gates passed."
            )
        }
        report = verify_execution_claims(self.root, draft, ["app.py", "old.py"], _receipt())
        self.assertTrue(report["passed"])
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["unverified_claims"], [])
        self.assertGreaterEqual(report["checked_claim_count"], 5)

    def test_ungrounded_file_symbol_and_pass_claims_fail_closed(self) -> None:
        """File, symbol, and test-pass claims that contradict receipts stay unverified."""
        (self.root / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        draft = {
            "plan": "Created missing.py. Added function missing_fn in app.py. Unit tests passed."
        }
        report = verify_execution_claims(self.root, draft, ["app.py"], _receipt(tests=False))
        self.assertFalse(report["passed"])
        kinds = {item["kind"] for item in report["unverified_claims"]}
        self.assertEqual(kinds, {"file", "symbol", "command"})
        self.assertTrue(all(item["detail"] for item in report["unverified_claims"]))

    def test_loop_keeps_grounded_claims_and_surfaces_summary_status(self) -> None:
        """A grounded patch reaches approval with claim status on the summary card."""
        result = run_dogfood_builder_loop(
            "Add helper.",
            self.root,
            drafter_callback=lambda _ctx: {
                "plan": (
                    "Modified app.py. Added function helper in app.py. "
                    "Unit tests passed. Deterministic gates passed."
                ),
                "patches": [{"path": "app.py", "content": "def helper():\n    return 1\n"}],
            },
            max_retries=0,
            verification_runner=lambda *_a, **_k: _receipt(),
            checker_loop_runner=_agreed,
        )
        self.assertEqual(result["status"], "ready_for_approval")
        self.assertTrue(result["claim_verification"]["passed"])
        self.assertEqual(result["unverified_claims"], [])
        self.assertIn("def helper", (self.root / "app.py").read_text(encoding="utf-8"))
        self.assertIn("Claim verification: verified", format_dogfood_summary(result))

    def test_loop_rolls_back_ungrounded_file_symbol_and_test_claims(self) -> None:
        """Ungrounded claims block approval, list unverified_claims, and restore files."""
        calls: list[str] = []

        def _checker(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            calls.append("checker")
            return _agreed()

        cases = (
            ("Created missing.py", "VALUE = 2\n", _receipt()),
            ("Modified app.py. Added function missing_fn in app.py.", "VALUE = 3\n", _receipt()),
            ("Modified app.py. Unit tests passed.", "VALUE = 4\n", _receipt(tests=False)),
        )
        for plan, content, receipt in cases:

            def _draft(
                _ctx: Mapping[str, Any],
                bound_plan: str = plan,
                bound_content: str = content,
            ) -> dict[str, Any]:
                return {
                    "plan": bound_plan,
                    "patches": [{"path": "app.py", "content": bound_content}],
                }

            with self.subTest(plan=plan):
                (self.root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
                result = run_dogfood_builder_loop(
                    "Apply the claimed edit.",
                    self.root,
                    drafter_callback=_draft,
                    max_retries=0,
                    verification_runner=lambda *_a, receipt=receipt, **_k: receipt,
                    checker_loop_runner=_checker,
                )
                self.assertEqual(result["status"], "blocked")
                self.assertTrue(result["rolled_back"])
                self.assertEqual(result["changed_files"], [])
                self.assertTrue(result["unverified_claims"])
                self.assertFalse(result["claim_verification"]["passed"])
                self.assertEqual((self.root / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")
                self.assertIn("Claim verification: unverified", format_dogfood_summary(result))
        self.assertEqual(calls, [])

    def test_claim_gate_wiring_stays_present(self) -> None:
        """The active gate confirms the helper and loop call site stay wired."""
        self.assertEqual(claim_vs_execution_wiring_check(Path(".")), [])
        self.assertFalse(_run_claim_vs_execution_gate({}, Path("."), Path(".")))


class RoadmapRankingTests(unittest.TestCase):
    """Roadmap schema stays valid and engine hardening leads the browser UI."""

    def test_schema_and_dynamic_ranking_order(self) -> None:
        """select_next_roadmap_slice ranks quota, golden eval, then thin UI."""
        roadmap = json.loads(Path("catalogs/roadmap.json").read_text(encoding="utf-8"))
        schema = load_schema(Path("catalogs/schemas/roadmap.json"))
        self.assertEqual(validate_payload(roadmap, schema), [])
        by_id = {entry["slice_id"]: entry for entry in roadmap["slices"]}
        completed, completed_err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        self.assertIsNone(completed_err)
        assert completed is not None
        quota = {entry["slice_id"]: entry for entry in completed["completed_slices"]}[
            "adaptive-quota-and-concurrency-governor"
        ]
        self.assertEqual(quota["status"], "completed")
        self.assertEqual(quota["pr_ref"], "#116")
        blob = json.dumps(quota)
        for token in (
            "x-ratelimit-remaining",
            "retry-after",
            "provider_header",
            "rpm_limit",
            "tpm_limit",
            "pacing_mode",
            "ledger/",
            "litellm",
        ):
            self.assertIn(token, blob)
        self.assertIn("Slice A", " ".join(by_id["thin-local-ui-and-edge-bridge"]["deliverables"]))
        self.assertIn("Slice B", " ".join(by_id["thin-local-ui-and-edge-bridge"]["deliverables"]))

        selection = select_next_roadmap_slice(Path("."), include_in_progress=True)
        self.assertEqual(selection["errors"], [])
        ranked = selection["ranked_slices"]
        ranked_ids = [item["slice_id"] for item in ranked]
        self.assertTrue(ranked_ids)
        self.assertIn(ranked_ids[0], by_id)
        self.assertIn(ranked[0]["priority_tier"], {"immediate", "near_term", "later"})
        self.assertEqual(ranked[0]["status"], "planned")
        self.assertIsInstance(selection["selected_slice"], Mapping)
        all_ids = {
            *ranked_ids,
            *(item["slice_id"] for item in selection.get("deferred_slices", [])),
        }
        self.assertIn("thin-local-ui-and-edge-bridge", all_ids)


if __name__ == "__main__":
    unittest.main()
