"""Bounded AuditVerdict repair, distinct-checker failover, and fail-closed rollback."""

from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from unittest import mock

from adapters import run_dogfood_builder_loop
from adapters.model_check_parts.gate_loop import run_drafter_checker_gate_loop

_DRAFTER_TEXT = "The draft states the requested header update clearly."
_CONSISTENCY = (
    "consistency: agreed=true conflicts with non-empty mismatches, "
    "unverified_claims, or scope_violations"
)
_BAD: dict[str, Any] = {
    "verdict": "approved",
    "agreed": True,
    "mismatches": ["The header still names the prior title."],
    "unverified_claims": [],
    "scope_violations": [],
    "blocking_gate_ids": [],
    "confidence": 0.4,
    "plain_english_summary": "The draft aligns and lists one concrete mismatch.",
}
_GOOD: dict[str, Any] = {
    "verdict": "approved",
    "agreed": True,
    "mismatches": [],
    "unverified_claims": [],
    "scope_violations": [],
    "blocking_gate_ids": [],
    "confidence": 0.91,
    "plain_english_summary": "The draft aligns with the prompt and the input.",
}


def _models(*slot_ids: str) -> dict[str, Any]:
    """Return a minimal synthetic models catalog with zero provider endpoints."""
    return {
        "models": [
            {
                "model_id": slot_id,
                "status": "planned",
                "delegation_tier": "routine_local",
                "description": "Synthetic slot for AuditVerdict repair.",
            }
            for slot_id in slot_ids
        ]
    }


def _report(slot_id: str, role: str, text: str, parsed: Mapping[str, Any] | None) -> dict[str, Any]:
    """Build one ok model-check report with affirmative text."""
    return {
        "status": "ok",
        "role": role,
        "model_id": slot_id,
        "upstream_model": f"{slot_id}-upstream",
        "output_text": text,
        "parsed_json": dict(parsed) if isinstance(parsed, Mapping) else None,
        "input_tokens": 8,
        "output_tokens": 4,
        "latency_ms": 12,
        "estimated_cost_usd": 0.0,
        "delegation_tier": "routine_local",
    }


def _loop(**extra: Any) -> dict[str, Any]:
    """Run one gate loop over the synthetic catalog."""
    return run_drafter_checker_gate_loop(
        "Summarize the slice affirmatively.",
        "The header update is the requested change.",
        drafter_slot_id="slot_drafter",
        models_catalog=_models("slot_drafter", "slot_checker_a", "slot_checker_b"),
        routers_catalog={"routers": []},
        expect_audit_verdict=True,
        prefer_distinct_checker=True,
        **extra,
    )


class TestAuditVerdictRepair(unittest.TestCase):
    """Verify one repair retry, one distinct failover, and fail-closed rollback."""

    def test_repair_retry_feeds_consistency_findings_and_accepts_revised_verdict(self) -> None:
        """The second checker call receives the exact consistency findings and clears them."""
        calls: list[tuple[str, str, str]] = []

        def fake(slot_id: str, _prompt: str, input_text: str = "", **kwargs: Any) -> dict[str, Any]:
            role = str(kwargs.get("role") or "drafter")
            calls.append((slot_id, role, input_text))
            if role == "drafter":
                return _report(slot_id, role, _DRAFTER_TEXT, None)
            parsed = _GOOD if input_text.find(_CONSISTENCY) >= 0 else _BAD
            text = json.dumps(parsed)
            return _report(slot_id, role, text, parsed)

        with mock.patch("adapters.model_check.run_model_check", side_effect=fake):
            report = _loop(checker_slot_id="slot_checker_a")

        checker_calls = [item for item in calls if item[1] == "mismatch_checker"]
        self.assertEqual(len(checker_calls), 2)
        self.assertIn(_CONSISTENCY, checker_calls[1][2])
        self.assertEqual(report["agreement_status"], "agreed")
        self.assertEqual(report["status"], "ok")
        repair = report["mismatch_checker"]["audit_verdict_repair"]
        self.assertEqual(repair["outcome"], "repaired")
        self.assertIn(_CONSISTENCY, repair["findings"])
        self.assertFalse(report["routing"]["failover_occurred"])

    def test_unresolved_repair_failovers_to_the_next_distinct_checker(self) -> None:
        """A still-inconsistent repair yields once to the next healthy distinct checker."""
        calls: list[str] = []

        def fake(
            slot_id: str, _prompt: str, _input_text: str = "", **kwargs: Any
        ) -> dict[str, Any]:
            role = str(kwargs.get("role") or "drafter")
            calls.append(f"{role}:{slot_id}")
            if role == "drafter":
                return _report(slot_id, role, _DRAFTER_TEXT, None)
            parsed = _GOOD if slot_id == "slot_checker_b" else _BAD
            return _report(slot_id, role, json.dumps(parsed), parsed)

        with mock.patch("adapters.model_check.run_model_check", side_effect=fake):
            report = _loop()

        self.assertEqual(
            calls,
            [
                "drafter:slot_drafter",
                "mismatch_checker:slot_checker_a",
                "mismatch_checker:slot_checker_a",
                "mismatch_checker:slot_checker_b",
            ],
        )
        self.assertEqual(report["agreement_status"], "agreed")
        self.assertTrue(report["routing"]["failover_occurred"])
        self.assertEqual(report["mismatch_checker"]["model_id"], "slot_checker_b")
        self.assertEqual(report["mismatch_checker"]["audit_verdict_repair"]["outcome"], "failover")

    def test_persistent_invalid_verdict_blocks_without_a_further_repair(self) -> None:
        """A pinned checker that stays inconsistent blocks after exactly one repair retry."""
        checker_calls = 0

        def fake(
            slot_id: str, _prompt: str, _input_text: str = "", **kwargs: Any
        ) -> dict[str, Any]:
            nonlocal checker_calls
            role = str(kwargs.get("role") or "drafter")
            if role == "drafter":
                return _report(slot_id, role, _DRAFTER_TEXT, None)
            checker_calls += 1
            return _report(slot_id, role, json.dumps(_BAD), _BAD)

        with mock.patch("adapters.model_check.run_model_check", side_effect=fake):
            report = _loop(checker_slot_id="slot_checker_a")

        self.assertEqual(checker_calls, 2)
        self.assertEqual(report["agreement_status"], "blocked")
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(
            report["mismatch_checker"]["audit_verdict_repair"]["outcome"], "unresolved"
        )
        self.assertIn("strict validation", report["agreement_summary"])

    def test_dogfood_rolls_back_when_the_verdict_stays_inconsistent(self) -> None:
        """Persistent invalid AuditVerdict blocks the dogfood run and restores the workspace."""
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            workspace.mkdir()
            target = workspace / "app.py"
            original = "VALUE = 1\n"
            target.write_text(original, encoding="utf-8")

            def fake(
                slot_id: str, _prompt: str, _input_text: str = "", **kwargs: Any
            ) -> dict[str, Any]:
                role = str(kwargs.get("role") or "drafter")
                if role == "drafter":
                    return _report(slot_id, role, _DRAFTER_TEXT, None)
                return _report(slot_id, role, json.dumps(_BAD), _BAD)

            def drafter(_ctx: Mapping[str, Any]) -> dict[str, Any]:
                return {
                    "plan": "Update the value.",
                    "patches": [
                        {
                            "path": "app.py",
                            "action": "replace",
                            "old_text": original,
                            "new_text": "VALUE = 2\n",
                        }
                    ],
                }

            def verification(
                _root: Path, changed_files: Sequence[str] = (), **_kwargs: Any
            ) -> dict[str, Any]:
                self.assertEqual(list(changed_files), ["app.py"])
                return {
                    "passed": True,
                    "status": "passed",
                    "summary": "Verification checks passed.",
                    "checks": {},
                }

            with mock.patch("adapters.model_check.run_model_check", side_effect=fake):
                result = run_dogfood_builder_loop(
                    "Update VALUE in app.py.",
                    workspace,
                    drafter_callback=drafter,
                    target_files=("app.py",),
                    catalog_root=Path(".").resolve(),
                    verification_runner=verification,
                    max_retries=0,
                )
            self.assertEqual(result["status"], "blocked")
            self.assertTrue(result["rolled_back"])
            self.assertEqual(result["checker_verdict"]["agreement_status"], "blocked")
            self.assertEqual(target.read_text(encoding="utf-8"), original)
