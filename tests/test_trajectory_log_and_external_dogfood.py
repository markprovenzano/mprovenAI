"""Tests for redacted JSONL trajectory logging and external low-stakes dogfood mode."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from collections.abc import Mapping
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

import adapters
from adapters.dogfood import main as dogfood_cli_main
from adapters.model_check import main as model_check_cli_main

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    module_boundary_check,
    sandbox_boundary_check,
    static_security_scan,
)
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.runtime_policy import RL_TRAJECTORY_SCHEMA_PATH, verify_telemetry_redaction
from mprovenAI.harness.validate import load_schema, validate_payload


def _chat(content: str) -> adapters.HttpTransportResponse:
    usage = {"prompt_tokens": 24, "completion_tokens": 12}
    body = json.dumps({"choices": [{"message": {"content": content}}], "usage": usage})
    return adapters.HttpTransportResponse(200, body, {"Content-Type": "application/json"}, 15)


def _models() -> dict[str, Any]:
    raw, err = load_catalog_payload(Path("catalogs/models.json"))
    assert err is None and isinstance(raw, Mapping)
    b = {**raw["models"][0], "upstream_model": "alpha-v1", "status": "active", "fallback_chain": []}
    c = {**b, "model_id": "syn_c", "provider": "s_c", "privacy_tier": "cloud_zero_retention"}
    c.update(
        endpoint_url="https://c.invalid/v1/chat/completions",
        secret_ref=None,
        upstream_model="beta-v1",
    )
    return {"models": [{**b, "model_id": "syn_d"}, c]}


def _verdict(verdict: str, agreed: bool, summary: str, mm: list[str] | None = None) -> str:
    d: dict[str, Any] = {"verdict": verdict, "agreed": agreed, "mismatches": mm or []}
    d.update(unverified_claims=[], scope_violations=[], blocking_gate_ids=[])
    d.update(confidence=0.94, plain_english_summary=summary)
    return json.dumps(d)


def _traj(**extra: Any) -> dict[str, Any]:
    d: dict[str, Any] = {"harness_id": "dev", "step_name": "gate", "phase_before": "DRAFT"}
    d.update(phase_after="OK", status="reviewed", reward_signal=0.98)
    d.update(goal_complexity="standard", attempt_count=1, **extra)
    return d


def _bump(val: int) -> Any:
    op = {"path": "app.py", "action": "replace", "old_text": "VALUE = 1"}
    op["new_text"] = f"VALUE = {val}"
    return lambda _c: {"plan": f"Set {val}", "patches": [op]}


def _lines(path: str | Path) -> list[str]:
    return Path(path).read_text(encoding="utf-8").splitlines()


class TestTrajectoryLogAndExternalDogfood(unittest.TestCase):
    """Verify append-only JSONL trajectory logging and external low-stakes dogfood runs."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ext = self.root / "external_repo"
        self.ext.mkdir()
        (self.ext / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

    def _run_ext(self, val: int, replies: list[Any], **kw: Any) -> dict[str, Any]:
        it = iter(replies)
        return adapters.run_dogfood_builder_loop(
            f"Bump VALUE to {val}.",
            self.ext,
            external_workspace=True,
            drafter_callback=_bump(val),
            models_catalog=_models(),
            drafter_slot_id="syn_d",
            checker_slot_id="syn_c",
            http_transport=lambda *_a: next(it),
            **kw,
        )

    def test_append_trajectory_jsonl_redacts_validates_and_fails_closed(self) -> None:
        """append_trajectory_jsonl writes compact redacted JSONL and blocks invalid/leaked data."""
        log, append_fn = (
            self.root / "nested" / "trajectories.jsonl",
            adapters.append_trajectory_jsonl,
        )
        sec, mail = "gsk_" + "A" * 30, "alice@example.com"
        p1 = append_fn(log, _traj(step_name=f"check {sec} {mail}"))
        p2 = append_fn(log, _traj(step_name="step2", status="blocked", phase_after=None))
        lines = _lines(log)
        self.assertEqual((p1, len(lines)), (p2, 2))
        schema = load_schema(RL_TRAJECTORY_SCHEMA_PATH)
        for line in lines:
            parsed = json.loads(line)
            self.assertTrue(sec not in line and mail not in line)
            self.assertEqual(
                validate_payload(parsed, schema)
                + verify_telemetry_redaction(parsed, check_pii=True),
                [],
            )
            self.assertEqual(line, json.dumps(parsed, sort_keys=True, separators=(",", ":")))
        step0 = json.loads(lines[0])["step_name"]
        self.assertTrue("[REDACTED]" in step0 and "[REDACTED_PII]" in step0)

        bad_log = self.root / "never_created" / "bad.jsonl"
        for bad in ({"harness_id": "dev"}, _traj(unexpected_field=True)):
            with self.assertRaises(ValueError):
                append_fn(bad_log, bad)
        red_patch = patch(
            "adapters.model_check_parts.telemetry_log.verify_telemetry_redaction",
            return_value=["secret:groq_api_key"],
        )
        with red_patch, self.assertRaises(ValueError):
            append_fn(bad_log, _traj())
        self.assertFalse(bad_log.exists())
        with self.assertRaises(ValueError):
            append_fn(Path("catalogs/trajectories.jsonl"), _traj())

    def test_model_check_and_dogfood_wire_trajectory_log(self) -> None:
        """model_check --gate-loop and dogfood record trajectory_log_path and append JSONL."""
        mc_log = self.root / "logs" / "model_check.jsonl"
        it = iter([_chat("Clean draft."), _chat("Zero mismatches confirmed cleanly.")])
        rep = adapters.run_drafter_checker_gate_loop(
            "Summarize cleanly.",
            "Input text.",
            drafter_slot_id="syn_d",
            checker_slot_id="syn_c",
            models_catalog=_models(),
            http_transport=lambda *_a: next(it),
            trajectory_log_path=mc_log,
        )
        self.assertEqual((rep["status"], rep["trajectory_log_path"]), ("ok", str(mc_log.resolve())))
        self.assertIn("Trajectory log:", adapters.format_model_check_summary(rep))
        self.assertEqual(len(_lines(mc_log)), 1)

        seen: dict[str, Any] = {}

        def fake_loop(*_a: Any, **kw: Any) -> dict[str, Any]:
            seen.update(kw)
            return {
                "status": "ok",
                "agreement_status": "agreed",
                "trajectory_log_path": str(mc_log),
            }

        buf, argv = (
            io.StringIO(),
            ["--gate-loop", "--prompt", "Hi.", "--trajectory-log", str(mc_log)],
        )
        mc_p = patch("adapters.model_check.run_drafter_checker_gate_loop", side_effect=fake_loop)
        with mc_p, redirect_stdout(buf):
            rc = model_check_cli_main(argv)
        self.assertEqual((rc, seen.get("trajectory_log_path")), (0, str(mc_log)))
        self.assertIn("Trajectory log:", buf.getvalue())

        df_log = self.root / "logs" / "dogfood.jsonl"
        ok_s = {"status": "ok", "agreement_status": "agreed", "agreement_summary": "Aligned."}
        synth = adapters.run_dogfood_builder_loop(
            "Update VALUE.",
            self.ext,
            external_workspace=True,
            dry_run=True,
            trajectory_log_path=df_log,
            drafter_callback=_bump(2),
            checker_loop_runner=lambda *_a, **_k: ok_s,
        )
        self.assertEqual(synth["status"], "ready_for_approval")
        self.assertEqual(synth["trajectory_log_path"], str(df_log.resolve()))
        self.assertIn("Trajectory log:", adapters.format_dogfood_summary(synth))
        self.assertEqual(json.loads(_lines(df_log)[0])["step_name"], "dogfood_builder_loop")

    def test_external_workspace_dogfood_verifies_rolls_back_and_catches_defects(self) -> None:
        """External mode anchors catalogs, confines edits, verifies, and rolls back cleanly."""
        cwd = Path.cwd().resolve()
        self.assertEqual(adapters.resolve_catalog_root(self.ext, external_workspace=True), cwd)
        self.assertEqual(adapters.resolve_catalog_root(self.ext), cwd)

        t_log = self.root / "ext_traj.jsonl"
        ok = self._run_ext(
            2,
            [_chat("Aligned."), _chat(_verdict("approved", True, "Clean."))],
            target_files=("app.py",),
            dry_run=True,
            trajectory_log_path=t_log,
        )
        self.assertEqual((ok["status"], ok["rolled_back"]), ("ready_for_approval", True))
        self.assertTrue(
            ok["approval_required"] and ok["external_workspace"] and not ok["catalogs_mutated"]
        )
        self.assertEqual((self.ext / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")
        self.assertEqual(set(ok["verification"]["checks"]), {"secret_pii_scan", "compileall"})
        self.assertEqual(json.loads(_lines(t_log)[0])["step_name"], "dogfood_diff_review")

        rej = self._run_ext(
            3, [_chat("Reviewed."), _chat(_verdict("changes_requested", False, "Doc.", ["Doc"]))]
        )
        self.assertEqual((rej["status"], rej["rolled_back"]), ("disagreement_flagged", True))
        self.assertEqual((self.ext / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")

        esc_op = {"path": "../escape.py", "action": "write", "content": "x = 1\n"}
        esc = adapters.run_dogfood_builder_loop(
            "Escape.",
            self.ext,
            external_workspace=True,
            drafter_callback=lambda _c: {"plan": "Bad", "patches": [esc_op]},
        )
        self.assertEqual(esc["status"], "blocked")

        verify, leaked = adapters.run_dogfood_verification, "gsk_" + "Z" * 30
        for fname, text, key in (
            ("bad.py", "def broken(:\n    pass\n", "compileall"),
            ("leak.py", f'TOKEN = "{leaked}"\n', "secret_pii_scan"),
        ):
            (self.ext / fname).write_text(text, encoding="utf-8")
            res = verify(self.ext, changed_files=(fname,), external_workspace=True)
            self.assertTrue(not res["passed"] and key in res["failed_checks"])
            self.assertNotIn(leaked, json.dumps(res))
            (self.ext / fname).unlink()

        t_dir = self.ext / "tests"
        t_dir.mkdir()
        (t_dir / "test_app.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n  def test_ok(self): pass\n",
            encoding="utf-8",
        )
        for run_t in (True, False):
            res = verify(
                self.ext,
                changed_files=("app.py",),
                external_workspace=True,
                run_tests_enabled=run_t,
            )
            self.assertEqual((res["passed"], "unittest" in res["checks"]), (True, run_t))

    def test_dogfood_cli_flags_and_quality_invariants(self) -> None:
        """Dogfood CLI forwards external flags and touched modules uphold size/boundary caps."""
        seen: dict[str, Any] = {}

        def fake_runner(task: str, workspace: str, **kw: Any) -> dict[str, Any]:
            seen.update(task=task, workspace=workspace, **kw)
            res: dict[str, Any] = {"status": "ready_for_approval", "summary": "Verified."}
            res.update(external_workspace=True, dry_run=True, rolled_back=True)
            res["trajectory_log_path"] = kw.get("trajectory_log_path")
            return res

        buf, cwd, cli_log = io.StringIO(), str(Path.cwd()), str(self.root / "cli.jsonl")
        argv = (
            f"--task Update. --workspace {self.ext} --external-workspace "
            f"--catalog-root {cwd} --trajectory-log {cli_log} --dry-run --skip-tests"
        ).split()
        with redirect_stdout(buf):
            rc = dogfood_cli_main(argv, loop_runner=fake_runner)
        self.assertEqual((rc, seen["external_workspace"], seen["catalog_root"]), (0, True, cwd))
        self.assertEqual(seen["verification_options"], {"run_tests_enabled": False})
        card = buf.getvalue()
        self.assertTrue("external dry-run" in card and "Trajectory log:" in card)
        self.assertEqual(negative_framing_detector(card) + stateful_drift_detector(card), [])

        mc = ("telemetry_log", "gate_loop", "cli", "reports", "verdict")
        df = ("external_workspace", "verifier", "loop", "cli")
        caps = {
            **{f"adapters/model_check_parts/{n}.py": 350 for n in mc},
            **{f"adapters/dogfood_parts/{n}.py": 350 for n in df},
            "adapters/__init__.py": 350,
            "adapters/model_check_parts/telemetry_log.py": 120,
            "adapters/dogfood_parts/cli.py": 250,
            __file__: 300,
        }
        for p, cap in caps.items():
            self.assertLessEqual(len(_lines(p)), cap, p)
        ps = [Path(p) for p in caps]
        self.assertEqual(
            complexity_cap_check(ps, max_complexity=10) + static_security_scan(ps[:-1]), []
        )
        self.assertEqual(module_boundary_check() + sandbox_boundary_check(Path(".")), [])


if __name__ == "__main__":
    unittest.main()
