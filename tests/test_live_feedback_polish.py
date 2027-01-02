"""Deterministic tests for replace line guards, dogfood AuditVerdict, and CLI UX polish."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

import adapters
from adapters import (
    HttpTransportResponse,
    SandboxProcessResult,
    apply_patch_set,
    build_dogfood_sandbox_policy,
    format_dogfood_summary,
    format_model_check_summary,
    run_dogfood_builder_loop,
)
from adapters.dogfood_parts.context import _DRAFTER_INSTRUCTION
from adapters.model_check import main as model_check_cli_main

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    module_boundary_check,
    sandbox_boundary_check,
    static_security_scan,
)
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.runtime_policy import scan_payload_sensitive_data, select_next_roadmap_slice


def _chat_ok(content: str) -> HttpTransportResponse:
    usage = {"prompt_tokens": 30, "completion_tokens": 15}
    body = json.dumps({"choices": [{"message": {"content": content}}], "usage": usage})
    return HttpTransportResponse(200, body, {"Content-Type": "application/json"}, 18)


def _ok_sb(_a: Sequence[str], _c: Path, _e: Mapping[str, str], _t: float) -> SandboxProcessResult:
    return SandboxProcessResult(0, b"PASS\nOK\n", b"", False)


def _two_slot_models() -> dict[str, Any]:
    raw, err = load_catalog_payload(Path("catalogs/models.json"))
    assert err is None and isinstance(raw, Mapping)
    b = {**raw["models"][0], "upstream_model": "a", "status": "active", "fallback_chain": []}
    c = {**b, "model_id": "syn_c", "provider": "s_c", "privacy_tier": "cloud_zero_retention"}
    c["endpoint_url"], c["secret_ref"], c["upstream_model"] = "https://c.invalid/v1", None, "b"
    return {"models": [{**b, "model_id": "syn_d"}, c]}


def _verdict(verdict: str, agreed: bool, summary: str, **extra: Any) -> str:
    d: dict[str, Any] = {"verdict": verdict, "agreed": agreed, "confidence": 0.92}
    d.update(plain_english_summary=summary, unverified_claims=[], scope_violations=[])
    d.update(
        mismatches=extra.get("mismatches", []), blocking_gate_ids=extra.get("blocking_gate_ids", [])
    )
    return json.dumps(d)


def _rep(path: str, old_text: str, new_text: str) -> dict[str, Any]:
    return {"path": path, "action": "replace", "old_text": old_text, "new_text": new_text}


def _agreed_stub(*_a: Any, **_kw: Any) -> dict[str, Any]:
    return {"status": "ok", "agreement_status": "agreed", "agreement_summary": "Aligned."}


def _cli(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        return model_check_cli_main(argv), buf.getvalue()


class TestLiveFeedbackPolish(unittest.TestCase):
    """Verify replace line guard, dogfood AuditVerdict, compact CLI, and lazy exports."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.workspace = Path(self._tmp.name) / "workspace"
        self.workspace.mkdir()
        self.policy = build_dogfood_sandbox_policy(self.workspace, python_executable=sys.executable)

    def test_replace_whole_line_guard_blocks_partial_splices_and_allows_clean_edits(self) -> None:
        handoff = "## Housekeeping items for the next builder\n- Existing item.\n"
        (self.workspace / "HANDOFF.md").write_text(handoff, encoding="utf-8")
        (self.workspace / "crlf.md").write_bytes(handoff.replace("\n", "\r\n").encode("utf-8"))
        (self.workspace / "note.txt").write_text("alpha beta\nVALUE = 'old'\n", encoding="utf-8")

        partial = _rep("HANDOFF.md", "## Housekeeping items", "## Housekeeping items\n- Added.")
        res = apply_patch_set(self.workspace, [partial])
        self.assertEqual((res.applied, res.retryable), (False, True))
        self.assertIn("complete source line(s)", " ".join(res.violations))
        self.assertEqual((self.workspace / "HANDOFF.md").read_text(encoding="utf-8"), handoff)

        for bad in (
            _rep("HANDOFF.md", "## Housekeeping items", "## Housekeeping items updated"),
            _rep("note.txt", "beta", "beta\ndelta"),
            _rep("crlf.md", "## Housekeeping items", "## Housekeeping items\n- Added."),
        ):
            blocked = apply_patch_set(self.workspace, [bad])
            self.assertEqual((blocked.applied, blocked.retryable), (False, True), str(bad))

        full_old = "## Housekeeping items for the next builder"
        full_new = "## Housekeeping items for the next builder\n- Added."
        ok_lf = apply_patch_set(self.workspace, [_rep("HANDOFF.md", full_old, full_new)])
        ok_crlf = apply_patch_set(self.workspace, [_rep("crlf.md", full_old, full_new)])
        ok_val = apply_patch_set(self.workspace, [_rep("note.txt", "'old'", "'new'")])
        self.assertTrue(ok_lf.applied and ok_crlf.applied and ok_val.applied)
        self.assertEqual(
            (self.workspace / "HANDOFF.md").read_text(encoding="utf-8"),
            "## Housekeeping items for the next builder\n- Added.\n- Existing item.\n",
        )
        self.assertIn(b"\r\n- Added.\r\n", (self.workspace / "crlf.md").read_bytes())
        self.assertIn("VALUE = 'new'\n", (self.workspace / "note.txt").read_text(encoding="utf-8"))
        self.assertIn("complete source line(s)", _DRAFTER_INSTRUCTION)

        # Bounded self-repair recovers cleanly when attempt 1 sends a partial-line splice.
        (self.workspace / "HANDOFF.md").write_text(handoff, encoding="utf-8")
        seen_prev: list[str] = []

        def repair_drafter(ctx: Mapping[str, Any]) -> Mapping[str, Any]:
            seen_prev.append(str(ctx["previous_failure_summary"]))
            op = partial if ctx["attempt"] == 1 else _rep("HANDOFF.md", full_old, full_new)
            return {"plan": f"Attempt {ctx['attempt']}", "patches": [op]}

        repaired = run_dogfood_builder_loop(
            "Add housekeeping item.",
            self.workspace,
            drafter_callback=repair_drafter,
            max_retries=2,
            sandbox_policy=self.policy,
            process_runner=_ok_sb,
            checker_loop_runner=_agreed_stub,
        )
        self.assertEqual((repaired["status"], len(repaired["attempts"])), ("ready_for_approval", 2))
        self.assertIn("complete source line(s)", seen_prev[1])

    def test_dogfood_wires_expect_audit_verdict_rolls_back_and_surfaces_summary(self) -> None:
        (self.workspace / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        models, patch_op = _two_slot_models(), [_rep("app.py", "VALUE = 1", "VALUE = 2")]
        seen_kw: dict[str, Any] = {}

        def kw_stub(*_a: Any, **kw: Any) -> dict[str, Any]:
            seen_kw.update(kw)
            return _agreed_stub()

        def narrow_stub(
            _p: str,
            _d: str,
            *,
            harness_id: str,
            step_name: str,
            checker_prompt: str,
            auto_probe: bool = False,
        ) -> dict[str, Any]:
            assert harness_id and step_name and checker_prompt and not auto_probe
            return _agreed_stub()

        for stub in (kw_stub, narrow_stub):
            res = run_dogfood_builder_loop(
                "Update VALUE.",
                self.workspace,
                dry_run=True,
                drafter_callback=lambda _c: {"plan": "Update", "patches": patch_op},
                sandbox_policy=self.policy,
                process_runner=_ok_sb,
                checker_loop_runner=stub,
            )
            self.assertEqual(res["status"], "ready_for_approval")
        self.assertIs(seen_kw.get("expect_audit_verdict"), True)

        c1 = _verdict("changes_requested", False, "Update docstring.", mismatches=["Docstring."])
        c2 = _verdict("blocked", False, "Boundary block.", blocking_gate_ids=["boundary_gate"])
        for reply, exp_status, exp_summary in (
            (c1, "disagreement_flagged", "Update docstring."),
            (c2, "blocked", "Boundary block."),
            ('{"agreed": true}', "blocked", "AuditVerdict"),
        ):
            replies = iter([_chat_ok("Reviewed diff cleanly."), _chat_ok(reply), _chat_ok(reply)])
            res = run_dogfood_builder_loop(
                "Update VALUE to 2.",
                self.workspace,
                drafter_callback=lambda _c: {"plan": "Set 2", "patches": patch_op},
                sandbox_policy=self.policy,
                process_runner=_ok_sb,
                models_catalog=models,
                drafter_slot_id="syn_d",
                checker_slot_id="syn_c",
                http_transport=lambda *_a, it=replies: next(it),
            )
            self.assertEqual((res["status"], res["rolled_back"]), (exp_status, True))
            self.assertEqual((self.workspace / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            self.assertIn(exp_summary, format_dogfood_summary(res))

    def test_model_check_cli_compact_summary_default_and_json_flag(self) -> None:
        secret, email = "gsk_" + "P" * 30, "dev@example.com"
        single = {
            "status": "ok",
            "role": "drafter",
            "model_id": "local_gpu_default",
            "upstream_model": "fixture-local-model:1",
            "latency_ms": 42,
            "input_tokens": 50,
            "output_tokens": 20,
            "estimated_cost_usd": 0.0,
            "output_text": f"Clean draft for {email} using {secret}.",
            "guidance": "Single-slot check completed cleanly.",
            "catalogs_mutated": False,
        }
        checker = {
            **single,
            "role": "mismatch_checker",
            "model_id": "cloud_groq_fast",
            "upstream_model": "openai/gpt-oss-120b",
            "latency_ms": 88,
            "estimated_cost_usd": 0.0005,
        }
        gates = {"passed": False, "hit_count": 1, "hits": [{"gate_id": "secret_redaction_gate"}]}
        metrics = {
            "input_tokens": 100,
            "output_tokens": 40,
            "total_latency_ms": 130,
            "estimated_cost_usd": 0.0005,
        }
        gate_rep = {
            "status": "blocked",
            "agreement_status": "blocked",
            "agreement_summary": f"Gate blocked unredacted ref {secret}.",
            "drafter": single,
            "mismatch_checker": checker,
            "gates": gates,
            "metrics": metrics,
            "usage_snapshot": {"models": [{"model_id": f"slot_{i}"} for i in range(18)]},
            "catalogs_mutated": False,
        }

        with patch("adapters.model_check.run_model_check", return_value=single):
            rc1, s_plain = _cli(["--slot", "local_gpu_default", "--prompt", "Hi."])
            rc2, s_json = _cli(["--slot", "local_gpu_default", "--prompt", "Hi.", "--json"])
        self.assertEqual((rc1, rc2), (0, 0))
        with self.assertRaises(json.JSONDecodeError):
            json.loads(s_plain)
        self.assertIn("local_gpu_default (fixture-local-model:1)", s_plain)
        self.assertTrue(secret not in s_plain and email not in s_plain)
        self.assertEqual(json.loads(s_json)["model_id"], "local_gpu_default")

        with patch("adapters.model_check.run_drafter_checker_gate_loop", return_value=gate_rep):
            rc3, card = _cli(["--gate-loop", "--prompt", "Check."])
            rc4, g_json = _cli(["--gate-loop", "--prompt", "Check.", "--json"])
        self.assertEqual((rc3, rc4), (1, 1))
        self.assertLessEqual(len(card.strip().splitlines()), 12)
        for needle in (
            "Status: blocked (agreement: blocked)",
            "local_gpu_default (fixture-local-model:1)",
            "cloud_groq_fast (openai/gpt-oss-120b)",
            "Gates: blocked (1 hit(s): secret_redaction_gate)",
            "Draft excerpt:",
            "--json",
        ):
            self.assertIn(needle, card)
        self.assertTrue("slot_17" not in card and secret not in card)
        self.assertEqual(negative_framing_detector(card) + stateful_drift_detector(card), [])
        self.assertEqual(len(json.loads(g_json)["usage_snapshot"]["models"]), 18)
        self.assertIn("Status: ok", format_model_check_summary(single))

    def test_cli_zero_runtime_warning_lazy_exports_archival_and_invariants(self) -> None:
        """CLI emits zero RuntimeWarning, lazy exports work, PR #108 archived, and caps hold."""
        env = {**os.environ, "PYTHONPATH": "src", "PYTHONUTF8": "1"}
        for module_name in ("adapters.model_check", "adapters.dogfood"):
            proc = subprocess.run(
                [sys.executable, "-m", module_name, "--help"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("RuntimeWarning", proc.stderr)
        for name in (
            "format_model_check_summary",
            "run_dogfood_builder_loop",
            "validate_audit_verdict",
        ):
            self.assertTrue(name in adapters.__all__ and name in dir(adapters))
            self.assertTrue(callable(getattr(adapters, name)))
        missing_attr = "nonexistent_adapter_symbol_xyz"
        with self.assertRaises(AttributeError):
            getattr(adapters, missing_attr)

        roadmap, rm_err = load_catalog_payload(Path("catalogs/roadmap.json"))
        completed, done_err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        self.assertEqual((rm_err, done_err), (None, None))
        assert isinstance(roadmap, Mapping) and isinstance(completed, Mapping)
        open_by_id = {s["slice_id"]: s for s in roadmap["slices"]}
        done_by_id = {s["slice_id"]: s for s in completed["completed_slices"]}
        self.assertNotIn("role-contracts-and-handoff-schemas", open_by_id)
        archived = done_by_id["role-contracts-and-handoff-schemas"]
        self.assertEqual(
            (archived["status"], archived["pr_ref"], archived["merged_commit"]),
            ("completed", "#108", "6f68b7ed140e7e8531928495da11c4962f649f58"),
        )
        thin_ui = " ".join(open_by_id["thin-local-ui-and-edge-bridge"]["deliverables"]).lower()
        for token in ("bitwarden", "os_keyring", "master password"):
            self.assertIn(token, thin_ui)
        selection = select_next_roadmap_slice(Path("."), include_in_progress=True)
        ranked = selection["ranked_slices"]
        ranked_ids = [s["slice_id"] for s in ranked]
        self.assertIn(ranked_ids[0], open_by_id)
        self.assertIn(ranked[0]["priority_tier"], {"immediate", "near_term", "later"})
        all_ids = {*ranked_ids, *(s["slice_id"] for s in selection.get("deferred_slices", []))}
        self.assertIn("thin-local-ui-and-edge-bridge", all_ids)

        checked = [
            Path(p)
            for p in (
                "adapters/__init__.py",
                "adapters/dogfood_parts/patch_ops.py",
                "adapters/dogfood_parts/context.py",
                "adapters/dogfood_parts/loop.py",
                "adapters/model_check_parts/reports.py",
                "adapters/model_check_parts/cli.py",
                __file__,
            )
        ]
        for path in checked:
            self.assertLessEqual(len(path.read_text(encoding="utf-8").splitlines()), 400, str(path))
        self.assertEqual(complexity_cap_check(checked, max_complexity=10), [])
        self.assertEqual(static_security_scan(checked[:-1]), [])
        self.assertEqual(module_boundary_check() + sandbox_boundary_check(Path(".")), [])
        self.assertEqual(scan_payload_sensitive_data(dict(roadmap), check_pii=True), [])


if __name__ == "__main__":
    unittest.main()
