"""Deterministic tests and opt-in live smoke test for dogfood context, failover, and CLI."""

from __future__ import annotations

import ast
import io
import json
import os
import sys
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

from adapters import (
    EnvSecretResolver,
    HttpTransportResponse,
    SandboxProcessResult,
    build_dogfood_sandbox_policy,
    collect_target_file_context,
    draft_with_catalog_failover,
    format_dogfood_summary,
    run_dogfood_builder_loop,
)
from adapters.dogfood import main as dogfood_cli_main

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    module_boundary_check,
    sandbox_boundary_check,
    static_security_scan,
)
from mprovenAI.harness.runtime_policy import scan_payload_sensitive_data


def _synthetic_failover_catalog() -> dict[str, Any]:
    """Build a two-slot catalog derived from ``catalogs/models.json`` for failover tests."""
    raw, _err = load_catalog_payload(Path("catalogs/models.json"))
    assert isinstance(raw, Mapping)
    local_tpl = dict(raw["models"][0])
    cloud_tpl = dict(next(m for m in raw["models"] if m.get("secret_ref")))
    local_tpl.update(
        model_id="slot_primary_404",
        endpoint_url="http://localhost:11434/v1",
        upstream_model="missing-model",
        status="active",
        fallback_chain=["slot_cloud_healthy"],
    )
    cloud_tpl.update(
        model_id="slot_cloud_healthy",
        endpoint_url="https://provider.example.test/v1",
        upstream_model="healthy-cloud-model",
        secret_ref="secret://bitwarden/workspace/test_api_key",
        status="active",
        fallback_chain=[],
    )
    return {"models": [local_tpl, cloud_tpl]}


def _chat_response(content: str, status_code: int = 200) -> HttpTransportResponse:
    """Return a synthetic OpenAI-compatible HTTP response."""
    body = json.dumps(
        {
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 20},
        }
    )
    return HttpTransportResponse(status_code, body, {"Content-Type": "application/json"})


def _ok_sandbox_runner(
    _argv: Sequence[str], _cwd: Path, _env: Mapping[str, str], _timeout: float
) -> SandboxProcessResult:
    """Stub sandbox runner reporting clean deterministic gate and unittest success."""
    return SandboxProcessResult(0, b"PASS\nOK\n", b"", False)


def _checker_stub(agreement: str = "agreed", summary: str = "Diff matches slice goal.") -> Any:
    """Build a stub checker_loop_runner returning ``agreement`` and routing provenance."""
    return lambda *_a, **_kw: {
        "status": "ok" if agreement != "blocked" else "blocked",
        "agreement_status": agreement,
        "agreement_summary": summary,
        "gates": {"passed": agreement != "blocked"},
        "routing": {
            "drafter": {"model_id": "slot_cloud_healthy"},
            "checker": {"model_id": "slot_checker_healthy"},
        },
        "metrics": {"attempted_models": ["slot_cloud_healthy", "slot_checker_healthy"]},
    }


class DogfoodContextFailoverAndCliTests(unittest.TestCase):
    """Verify target context, drafter failover, dry-run rollback, CLI, and live smoke."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.workspace, self.outside = self.root / "workspace", self.root / "outside"
        (self.workspace / ".git").mkdir(parents=True)
        (self.workspace / ".git" / "config").write_text("[core]\n", encoding="utf-8")
        (self.workspace / "catalogs").mkdir()
        (self.workspace / "catalogs" / "sample.json").write_text("{}\n", encoding="utf-8")
        (self.workspace / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        self.outside.mkdir()
        (self.outside / "secret_host.txt").write_text("host-only-secret\n", encoding="utf-8")
        self.policy = build_dogfood_sandbox_policy(self.workspace, python_executable=sys.executable)

    def test_target_file_context_collection_truncation_blocking_and_redaction(self) -> None:
        """Context reader bounds length, blocks escapes/.git, and redacts secrets and PII."""
        raw_key, raw_email = "nvapi-" + "X" * 32, "owner@example.com"
        (self.workspace / "notes.txt").write_text(
            f"token={raw_key}\ncontact={raw_email}\n" + ("A" * 400), encoding="utf-8"
        )
        targets = [
            "app.py",
            "notes.txt",
            "new_module.py",
            "../outside/secret_host.txt",
            str(self.outside / "secret_host.txt"),
            ".git/config",
            ".GIT/HEAD",
            "catalogs",
        ]
        report = collect_target_file_context(self.workspace, targets, max_chars=220)
        self.assertEqual(report["included_files"], ["app.py", "notes.txt", "new_module.py"])
        self.assertTrue(report["truncated"])
        self.assertLessEqual(len(report["context_text"]), 220)
        self.assertIn("VALUE = 1", report["context_text"])
        self.assertEqual(len(report["blocked_paths"]), 5)
        self.assertNotIn("host-only-secret", report["context_text"])
        self.assertNotIn("[core]", report["context_text"])
        serialized = json.dumps(report)
        self.assertNotIn(raw_key, serialized)
        self.assertNotIn(raw_email, serialized)
        self.assertEqual(scan_payload_sensitive_data(report, check_pii=True), [])

        blocked = run_dogfood_builder_loop(
            "Inspect blocked target file.",
            self.workspace,
            target_files=(".git/config",),
            drafter_callback=lambda _c: {"plan": "unused", "patches": []},
        )
        self.assertEqual(blocked["status"], "blocked")
        self.assertIs(blocked["approval_required"], True)

    def test_drafter_reactive_failover_with_auto_probe_and_prompt_injection(self) -> None:
        """Drafter fails over from HTTP 404 slot to healthy cloud slot with backend handoff."""
        catalog = _synthetic_failover_catalog()
        resolver = EnvSecretResolver(
            env_getter={"MPROVENAI_SECRET_WORKSPACE_TEST_API_KEY": "tok-value"}.get
        )
        seen_bodies, seen_headers, seen_urls = [], [], []  # type: ignore[var-annotated]

        def fake_http(
            url: str, headers: Mapping[str, str], body: bytes, _timeout: int
        ) -> HttpTransportResponse:
            seen_urls.append(url)
            seen_headers.append(dict(headers))
            seen_bodies.append(body.decode("utf-8"))
            if "localhost" in url:
                return HttpTransportResponse(404, '{"error":"model missing"}', {})
            patch = {"path": "app.py", "action": "write", "content": "VALUE = 7\n"}
            return _chat_response(json.dumps({"plan": "Update VALUE to 7", "patches": [patch]}))

        doctor = {
            "ready": True,
            "usage_snapshot": {
                "snapshot_id": "probe-1",
                "captured_at": "2026-12-13T00:00:00Z",
                "models": [
                    {"model_id": "slot_primary_404", "health_status": "healthy"},
                    {"model_id": "slot_cloud_healthy", "health_status": "healthy"},
                ],
            },
            "slot_diagnostics": [
                {"model_id": "slot_cloud_healthy", "resolved_secret_backend": "local_env"}
            ],
        }
        with mock.patch("adapters.onboarding.run_runtime_doctor", return_value=doctor) as doc_mock:
            result = run_dogfood_builder_loop(
                "Update VALUE to 7 in app.py.",
                self.workspace,
                target_files=("app.py",),
                auto_probe=True,
                sandbox_policy=self.policy,
                process_runner=_ok_sandbox_runner,
                checker_loop_runner=_checker_stub("agreed"),
                models_catalog=catalog,
                routers_catalog=None,
                secret_resolver=resolver,
                http_transport=fake_http,
            )

        self.assertGreaterEqual(doc_mock.call_count, 1)
        self.assertEqual((result["status"], len(seen_urls)), ("ready_for_approval", 2))
        self.assertIn("VALUE = 1", seen_bodies[0])
        self.assertEqual(seen_headers[1].get("Authorization"), "Bearer tok-value")
        attempt = result["attempts"][0]
        self.assertEqual(attempt["drafter_slot_id"], "slot_cloud_healthy")
        self.assertEqual(attempt["attempted_models"], ["slot_primary_404", "slot_cloud_healthy"])
        self.assertEqual((self.workspace / "app.py").read_text(encoding="utf-8"), "VALUE = 7\n")
        self.assertEqual(scan_payload_sensitive_data(result, check_pii=True), [])
        direct = draft_with_catalog_failover(
            {"task": "Repair", "attempt": 2, "max_attempts": 2, "previous_failure_summary": "FAIL"},
            {"models_catalog": {"models": []}, "routers_catalog": None},
        )
        self.assertIn("error", direct)

    def test_dry_run_executes_full_verification_and_rolls_back_cleanly(self) -> None:
        """Dry-run executes patch, verification, and diff review then restores workspace."""
        result = run_dogfood_builder_loop(
            "Dry-run update app.py and create helper.",
            self.workspace,
            target_files=("app.py",),
            dry_run=True,
            drafter_callback=lambda ctx: {
                "plan": f"Dry run len={len(ctx['target_file_context'])}",
                "drafter_slot_id": "slot_cloud_healthy",
                "attempted_models": ["slot_cloud_healthy"],
                "patches": [
                    {"path": "app.py", "content": "VALUE = 99\n"},
                    {"path": "nested/helper.py", "content": "FLAG = True\n"},
                ],
            },
            sandbox_policy=self.policy,
            process_runner=_ok_sandbox_runner,
            checker_loop_runner=_checker_stub("agreed", "Dry-run diff aligns cleanly."),
        )
        self.assertEqual(
            (
                result["status"],
                result["changed_files"],
                result["checker_verdict"]["agreement_status"],
            ),
            ("ready_for_approval", ["app.py", "nested/helper.py"], "agreed"),
        )
        self.assertTrue(result["dry_run"] and result["rolled_back"] and result["approval_required"])
        self.assertIn("VALUE = 99", result["diff_preview"])
        self.assertEqual((self.workspace / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")
        self.assertFalse((self.workspace / "nested").exists())

    def test_cli_plain_english_vs_json_and_catalog_edit_protection(self) -> None:
        """CLI prints plain-English card by default, JSON with --json, and guards catalogs."""
        captured: list[dict[str, Any]] = []
        raw_secret = "gsk_" + "Q" * 30

        def fake_loop(task: str, workspace: str, **kwargs: Any) -> dict[str, Any]:
            captured.append({"task": task, "workspace": workspace, **kwargs})
            return {
                "status": "ready_for_approval",
                "summary": f"Verified slice cleanly (leak={raw_secret}).",
                "dry_run": bool(kwargs.get("dry_run", False)),
                "rolled_back": bool(kwargs.get("dry_run", False)),
                "approval_required": True,
                "catalogs_mutated": False,
                "changed_files": ["app.py"],
                "diff_preview": "--- a/app.py\n+++ b/app.py\n-VALUE = 1\n+VALUE = 2",
                "attempts": [
                    {
                        "attempt": 1,
                        "drafter_slot_id": "slot_cloud_healthy",
                        "attempted_models": ["slot_primary_404", "slot_cloud_healthy"],
                    }
                ],
                "verification": {"passed": True, "status": "passed", "summary": "All green."},
                "checker_verdict": {
                    "agreement_status": "agreed",
                    "agreement_summary": "Diff aligns with task.",
                    "routing": {"checker": {"model_id": "slot_checker_healthy"}},
                    "metrics": {"attempted_models": ["slot_checker_healthy"]},
                },
            }

        plain_buf, json_buf = io.StringIO(), io.StringIO()
        argv_plain = (
            f"--task=Update --target-file=app.py --test-target=tests/test_app.py "
            f"--workspace={self.workspace} --auto-probe --dry-run --scoped-gates --max-retries=2"
        ).split()
        with redirect_stdout(plain_buf):
            self.assertEqual(dogfood_cli_main(argv_plain, loop_runner=fake_loop), 0)
        plain_out = plain_buf.getvalue()
        for needle in (
            "Status: ready_for_approval",
            "dry-run (rolled back: yes)",
            "slot_cloud_healthy",
            "slot_primary_404",
            "Human approval required",
        ):
            self.assertIn(needle, plain_out)
        self.assertNotIn(raw_secret, plain_out)
        self.assertTrue(
            captured[0]["protect_catalogs"] and captured[0]["auto_probe"] and captured[0]["dry_run"]
        )

        argv_json = (
            f"--task=Allow --workspace={self.workspace} --allow-catalog-edits --json".split()
        )
        with redirect_stdout(json_buf):
            self.assertEqual(dogfood_cli_main(argv_json, loop_runner=fake_loop), 0)
        parsed = json.loads(json_buf.getvalue())
        self.assertEqual(parsed["status"], "ready_for_approval")
        self.assertNotIn(raw_secret, json_buf.getvalue())
        self.assertIs(captured[1]["protect_catalogs"], False)
        self.assertIn("Diff preview:", format_dogfood_summary(parsed))

    def test_module_size_complexity_boundary_and_roadmap_invariants(self) -> None:
        """Verify <=350/<=280/<=250/<=380 caps, McCabe <=10, boundary checks, and roadmap state."""
        sized = {
            "adapters/dogfood_parts/context.py": 280,
            "adapters/dogfood_parts/cli.py": 250,
            "adapters/dogfood_parts/loop.py": 350,
            "adapters/dogfood_parts/patcher.py": 350,
            "adapters/dogfood_parts/verifier.py": 350,
            "adapters/dogfood_parts/__init__.py": 350,
            "adapters/dogfood.py": 350,
            "adapters/__init__.py": 350,
        }
        paths = [Path(p) for p in sized]
        for raw_p, cap in sized.items():
            source = Path(raw_p).read_text(encoding="utf-8")
            self.assertLessEqual(len(source.splitlines()), cap, raw_p)
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.Import):
                    self.assertNotIn("subprocess", [a.name for a in node.names], raw_p)
                if isinstance(node, ast.ImportFrom):
                    self.assertNotEqual(node.module, "subprocess", raw_p)
        self.assertLessEqual(len(Path(__file__).read_text(encoding="utf-8").splitlines()), 380)
        self.assertEqual(complexity_cap_check(paths, max_complexity=10), [])
        self.assertEqual(static_security_scan(paths), [])
        self.assertEqual(module_boundary_check(), [])
        self.assertEqual(sandbox_boundary_check(Path(".")), [])
        rm, err = load_catalog_payload(Path("catalogs/roadmap.json"))
        done_cat, c_err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        assert err is None and c_err is None
        assert isinstance(rm, Mapping) and isinstance(done_cat, Mapping)
        slug = "autonomous-dogfood-builder-loop"
        self.assertNotIn(slug, {s["slice_id"] for s in rm["slices"]})
        done = next(s for s in done_cat["completed_slices"] if s["slice_id"] == slug)
        exp = ("completed", "#102", "4eb561c41b0e1a596b85faeffc6b74327f962e92")
        self.assertEqual((done["status"], done["pr_ref"], done["merged_commit"]), exp)

    @unittest.skipUnless(
        os.environ.get("MPROVENAI_RUN_LIVE_DOGFOOD_SMOKE") == "1",
        "Set MPROVENAI_RUN_LIVE_DOGFOOD_SMOKE=1 to execute the opt-in live dogfood smoke test.",
    )
    def test_opt_in_live_dogfood_smoke_dry_run_in_temp_workspace(self) -> None:
        """Opt-in live smoke test executing a 1-file dry-run edit with auto_probe=True."""
        (self.workspace / "smoke_target.py").write_text("GREETING = 'hello'\n", encoding="utf-8")
        (self.workspace / "tests").mkdir(exist_ok=True)
        (self.workspace / "tests" / "test_smoke_target.py").write_text(
            "import unittest\nimport smoke_target\n\nclass T(unittest.TestCase):\n"
            "    def test_greeting(self):\n"
            "        self.assertEqual(smoke_target.GREETING, 'hello mprovenAI')\n",
            encoding="utf-8",
        )
        result = run_dogfood_builder_loop(
            "Update GREETING in smoke_target.py to 'hello mprovenAI' so test_smoke_target passes.",
            self.workspace,
            target_files=("smoke_target.py",),
            test_targets=("tests/test_smoke_target.py",),
            auto_probe=True,
            dry_run=True,
            max_retries=1,
            verification_options={"run_gates_enabled": False},
        )
        self.assertTrue(result["dry_run"] and result["rolled_back"] and result["approval_required"])
        self.assertEqual(
            (self.workspace / "smoke_target.py").read_text(encoding="utf-8"), "GREETING = 'hello'\n"
        )
        self.assertEqual(scan_payload_sensitive_data(result, check_pii=True), [])


if __name__ == "__main__":
    unittest.main()
