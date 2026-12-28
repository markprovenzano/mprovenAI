"""Deterministic tests for sharded gate-loop loading, rollback guard, and CLI UX fixes."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters import (
    HttpTransportResponse,
    SandboxProcessResult,
    build_dogfood_sandbox_policy,
    format_doctor_summary,
    run_dogfood_builder_loop,
    run_drafter_checker_gate_loop,
)
from adapters.model_check import main as model_check_cli_main

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    module_boundary_check,
    sandbox_boundary_check,
    static_security_scan,
)
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.runtime_policy import RL_TRAJECTORY_SCHEMA_PATH, scan_payload_sensitive_data
from mprovenAI.harness.validate import load_schema, validate_payload


def _chat_ok(content: str) -> HttpTransportResponse:
    """Build a synthetic OpenAI-compatible 200 chat response."""
    body = json.dumps(
        {
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 24, "completion_tokens": 12},
        }
    )
    return HttpTransportResponse(200, body, {"Content-Type": "application/json"}, latency_ms=15)


def _ok_runner(
    _argv: Sequence[str], _cwd: Path, _env: Mapping[str, str], _timeout: float
) -> SandboxProcessResult:
    """Stub sandbox runner reporting clean gate and unit-test verification."""
    return SandboxProcessResult(0, b"PASS\nOK\n", b"", False)


class ShardedGateLoopRollbackAndCliTests(unittest.TestCase):
    """Verify sharded gate-loop loading, checker rollback safety, and model_check CLI UX."""

    def test_gate_loop_loads_sharded_models_catalog_when_omitted(self) -> None:
        """run_drafter_checker_gate_loop loads sharded catalogs/models/ when models_catalog=None."""
        replies = iter(
            [
                _chat_ok("Affirmative draft summary grounded strictly in input."),
                _chat_ok("Verified aligned with zero mismatches detected."),
            ]
        )
        report = run_drafter_checker_gate_loop(
            "Summarize the workspace contract affirmatively.",
            "Deterministic gates run ahead of state commits.",
            drafter_slot_id="local_gpu_default",
            checker_slot_id="local_gpu_reasoning",
            models_catalog=None,
            routers_catalog=None,
            secrets_catalog=None,
            allow_same_family=True,
            http_transport=lambda _u, _h, _b, _t: next(replies),
        )
        self.assertEqual((report["status"], report["agreement_status"]), ("ok", "agreed"))
        self.assertEqual(report["drafter"]["model_id"], "local_gpu_default")
        self.assertEqual(report["mismatch_checker"]["model_id"], "local_gpu_reasoning")
        self.assertFalse(report["catalogs_mutated"])
        schema = load_schema(RL_TRAJECTORY_SCHEMA_PATH)
        self.assertEqual(validate_payload(report["rl_trajectory_record"], schema), [])

    def test_dogfood_loop_rolls_back_and_redacts_when_checker_raises(self) -> None:
        """Unexpected checker errors roll back workspace changes and emit a redacted block."""
        raw_secret, raw_email = "sk-proj-" + "Z" * 30, "builder@example.com"

        def exploding_checker(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError(f"checker crash leaking Bearer {raw_secret} for {raw_email}")

        with tempfile.TemporaryDirectory() as tmp_dir:
            ws = Path(tmp_dir)
            (ws / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            policy = build_dogfood_sandbox_policy(ws, python_executable=sys.executable)
            patches = [
                {"path": "app.py", "action": "write", "content": "VALUE = 2\n"},
                {"path": "nested/helper.py", "action": "write", "content": "OK = True\n"},
            ]
            result = run_dogfood_builder_loop(
                "Update VALUE to 2 and add helper.",
                ws,
                target_files=("app.py",),
                drafter_callback=lambda _ctx: {"plan": "Modify app.py", "patches": patches},
                sandbox_policy=policy,
                process_runner=_ok_runner,
                checker_loop_runner=exploding_checker,
            )
            self.assertEqual((ws / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            self.assertFalse((ws / "nested").exists())

        self.assertEqual((result["status"], result["changed_files"]), ("blocked", []))
        self.assertTrue(result["rolled_back"] and result["approval_required"])
        self.assertFalse(result["catalogs_mutated"])
        self.assertIn("RuntimeError", result["summary"])
        serialized = json.dumps(result)
        self.assertNotIn(raw_secret, serialized)
        self.assertNotIn(raw_email, serialized)
        self.assertEqual(scan_payload_sensitive_data(result, check_pii=True), [])
        self.assertEqual(negative_framing_detector(result["summary"]), [])

    def test_cli_single_slot_and_checker_secret_backend_handoff(self) -> None:
        """--secret-backend rewrites slot secret_ref while honoring explicit --secret-ref."""
        seen_single: list[dict[str, Any]] = []
        seen_pair: list[dict[str, Any]] = []

        def fake_single(*_a: Any, **kw: Any) -> dict[str, Any]:
            seen_single.append(kw)
            return {"status": "ok", "catalogs_mutated": False}

        def fake_pair(*_a: Any, **kw: Any) -> dict[str, Any]:
            seen_pair.append(kw)
            return {"status": "ok", "catalogs_mutated": False}

        custom_ref = "secret://os_keyring/workspace/custom_key"
        with (
            patch("adapters.model_check.run_model_check", side_effect=fake_single),
            redirect_stdout(io.StringIO()),
        ):
            rc1 = model_check_cli_main(
                ["--slot", "cloud_groq_fast", "--secret-backend", "bitwarden", "--prompt", "Hi."]
            )
            rc2 = model_check_cli_main(
                f"--slot cloud_groq_fast --secret-backend bitwarden "
                f"--secret-ref {custom_ref} --prompt Hi.".split()
            )
        self.assertEqual((rc1, rc2), (0, 0))
        bw_ref = "secret://bitwarden/workspace/groq_api_key"
        self.assertEqual(seen_single[0]["secret_ref_override"], bw_ref)
        self.assertEqual(seen_single[1]["secret_ref_override"], custom_ref)

        pair_argv = [
            "--slot",
            "local_gpu_default",
            "--checker-slot",
            "cloud_groq_fast",
            "--secret-backend",
            "bitwarden",
            "--prompt",
            "Hi.",
        ]
        with (
            patch("adapters.model_check.run_drafter_and_checker", side_effect=fake_pair),
            redirect_stdout(io.StringIO()),
        ):
            rc3 = model_check_cli_main(pair_argv)
        self.assertEqual(rc3, 0)
        self.assertIsNone(seen_pair[0]["drafter_overrides"]["secret_ref"])
        self.assertEqual(seen_pair[0]["checker_overrides"]["secret_ref"], bw_ref)
        with self.assertRaises(ValueError):
            model_check_cli_main(["--slot", "cloud_groq_fast", "--secret-backend", "openbao"])

    def test_cli_doctor_summary_card_default_and_json_mode(self) -> None:
        """--doctor prints redacted plain-English summary by default and full JSON with --json."""
        raw_key, raw_email = "gsk_" + "K" * 30, "ops@example.com"
        doctor_report = {
            "status": "ready_local_and_cloud",
            "ready": True,
            "ready_slots": ["local_gpu_default", "cloud_groq_fast"],
            "ready_local_slots": ["local_gpu_default"],
            "ready_cloud_slots": ["cloud_groq_fast"],
            "discovered_local_models": ["fixture-local-model:1"],
            "default_secret_backend": "bitwarden",
            "slot_diagnostics": [
                {"model_id": "local_gpu_default", "health_status": "healthy", "reason": "ok"},
                {
                    "model_id": "cloud_openai_compatible_direct",
                    "health_status": "unavailable",
                    "reason": "endpoint unconfigured",
                },
                {
                    "model_id": "cloud_mistral_free",
                    "health_status": "unavailable",
                    "reason": "secret unset",
                },
            ],
            "next_steps": [f"Store key outside Git (leak={raw_key}, contact={raw_email})."],
            "catalogs_mutated": False,
        }
        plain_buf, json_buf = io.StringIO(), io.StringIO()
        with patch("adapters.onboarding.run_runtime_doctor", return_value=doctor_report):
            with redirect_stdout(plain_buf):
                rc_plain = model_check_cli_main(["--doctor"])
            with redirect_stdout(json_buf):
                rc_json = model_check_cli_main(["--doctor", "--json"])

        self.assertEqual((rc_plain, rc_json), (0, 0))
        plain_text = plain_buf.getvalue()
        with self.assertRaises(json.JSONDecodeError):
            json.loads(plain_text)
        for needle in (
            "Status: ready_local_and_cloud",
            "Default secret backend: bitwarden",
            "Ready local slots: local_gpu_default",
            "Discovered local models: fixture-local-model:1",
            "Ready cloud slots: cloud_groq_fast",
            "cloud_mistral_free (secret unset)",
            "--json",
        ):
            self.assertIn(needle, plain_text)
        self.assertNotIn("cloud_openai_compatible_direct", plain_text)
        self.assertNotIn(raw_key, plain_text)
        self.assertNotIn(raw_email, plain_text)
        self.assertEqual(negative_framing_detector(plain_text), [])
        self.assertEqual(stateful_drift_detector(plain_text), [])
        self.assertIn("Status: ready_local_and_cloud", format_doctor_summary(doctor_report))
        parsed_json = json.loads(json_buf.getvalue())
        self.assertEqual(parsed_json["status"], "ready_local_and_cloud")
        self.assertFalse(parsed_json["catalogs_mutated"])

    def test_size_complexity_boundary_and_unconditional_line_caps(self) -> None:
        """Modified modules obey <= 350 lines, McCabe <= 10, and unconditional line caps."""
        modified = [
            Path("adapters/model_check_parts/gate_loop.py"),
            Path("adapters/model_check_parts/reports.py"),
            Path("adapters/model_check_parts/constants.py"),
            Path("adapters/model_check_parts/cli.py"),
            Path("adapters/dogfood_parts/loop.py"),
            Path("adapters/model_check.py"),
            Path("adapters/__init__.py"),
        ]
        for path in modified:
            self.assertLessEqual(len(path.read_text(encoding="utf-8").splitlines()), 350, str(path))
        self.assertLessEqual(len(Path(__file__).read_text(encoding="utf-8").splitlines()), 260)
        self.assertEqual(complexity_cap_check(modified, max_complexity=10), [])
        self.assertEqual(static_security_scan(modified), [])
        self.assertEqual(module_boundary_check(), [])
        self.assertEqual(sandbox_boundary_check(Path(".")), [])
        gates_cat, err = load_catalog_payload(Path("catalogs/gates.json"))
        self.assertIsNone(err)
        assert isinstance(gates_cat, Mapping)
        by_id = {g["check_id"]: g for g in gates_cat["gates"]}
        self.assertNotIn("grandfathered_line_caps", by_id["complexity_cap"])
        gate_key = "catalog_onboarding_and_retention_gate"
        self.assertNotIn("grandfathered_catalog_line_caps", by_id[gate_key])


if __name__ == "__main__":
    unittest.main()
