"""Deterministic tests for the headless autonomous dogfood builder engine."""

from __future__ import annotations

import ast
import json
import os
import sys
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from unittest import mock

from adapters import (
    HttpTransportResponse,
    SandboxProcessResult,
    apply_patch_set,
    build_dogfood_sandbox_policy,
    resolve_dogfood_retry_cap,
    rollback_workspace_snapshot,
    run_dogfood_builder_loop,
    run_dogfood_verification,
    validate_patch_path,
)

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    module_boundary_check,
    sandbox_boundary_check,
    static_security_scan,
)
from mprovenAI.harness.runtime_policy import scan_payload_sensitive_data
from mprovenAI.harness.validate import load_schema, validate_payload


def _synthetic_models_catalog() -> dict[str, Any]:
    """Build a local-only two-slot catalog derived from ``catalogs/models.json``."""
    raw, _err = load_catalog_payload(Path("catalogs/models.json"))
    assert isinstance(raw, Mapping)
    t = {**raw["models"][0], "upstream_model": "alpha-v1", "status": "active", "fallback_chain": []}
    c = {
        **t,
        "model_id": "synthetic_checker",
        "provider": "s_c",
        "privacy_tier": "cloud_zero_retention",
    }
    c.update(
        endpoint_url="https://c.invalid/v1/chat/completions",
        secret_ref=None,
        upstream_model="beta-v1",
    )
    return {"models": [{**t, "model_id": "synthetic_drafter"}, c]}


def _mock_http_chat(content: str) -> HttpTransportResponse:
    """Return a synthetic OpenAI-compatible JSON chat completion HTTP response."""
    usage = {"prompt_tokens": 24, "completion_tokens": 16}
    body = json.dumps({"choices": [{"message": {"content": content}}], "usage": usage})
    return HttpTransportResponse(200, body, {"Content-Type": "application/json"})


def _checker_reply(agreement: str, summary: str, *, passed: bool = True) -> Any:
    """Build a stub checker_loop_runner returning ``agreement``."""
    return lambda *_a, **_kw: {
        "status": "ok" if passed else "blocked",
        "agreement_status": agreement,
        "agreement_summary": summary,
        "gates": {"passed": passed},
        "routing": {},
        "metrics": {},
    }


def _static_patch_drafter(target_path: str, content: str) -> Any:
    """Build a typed drafter callback writing ``content`` to ``target_path``."""
    return lambda _ctx: {
        "plan": f"Write {target_path}",
        "patches": [{"path": target_path, "content": content}],
    }


class AutonomousDogfoodLoopTests(unittest.TestCase):
    """Verify happy path, repair retry, rollback, boundary rejection, redaction, and caps."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.workspace = self.root / "workspace"
        self.outside = self.root / "outside"
        self.workspace.mkdir()
        self.outside.mkdir()
        (self.workspace / ".git").mkdir()
        (self.workspace / ".git" / "config").write_text("[core]\n", encoding="utf-8")
        (self.workspace / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.outside / "host.txt").write_text("host-data\n", encoding="utf-8")
        self.policy = build_dogfood_sandbox_policy(self.workspace, python_executable=sys.executable)

    def test_happy_path_patch_sandbox_verification_and_cross_model_agreement(self) -> None:
        """Happy-path patch passes sandboxed verification and cross-model diff agreement."""
        seen_argvs: list[tuple[str, ...]] = []

        def ok_runner(
            argv: Sequence[str], _cwd: Path, env: Mapping[str, str], _timeout: float
        ) -> SandboxProcessResult:
            seen_argvs.append(tuple(argv))
            self.assertEqual(env.get("PYTHONUTF8"), "1")
            return SandboxProcessResult(0, b"PASS all checks\nOK\n", b"", False)

        http_calls: list[str] = []

        def fake_http(
            _u: str, _h: Mapping[str, str], body: bytes, _t: int
        ) -> HttpTransportResponse:
            http_calls.append(body.decode("utf-8"))
            if len(http_calls) == 1:
                return _mock_http_chat("Diff aligns cleanly with the atomic slice goal.")
            return _mock_http_chat(
                '{"verdict":"approved","agreed":true,"mismatches":[],"unverified_claims":[],'
                '"scope_violations":[],"blocking_gate_ids":[],"confidence":0.95,'
                '"plain_english_summary":"Diff aligns cleanly with the atomic slice goal."}'
            )

        result = run_dogfood_builder_loop(
            "Update VALUE from 1 to 2 in app.py.",
            self.workspace,
            drafter_callback=_static_patch_drafter("app.py", "VALUE = 2\n"),
            test_targets=("tests/test_sample.py",),
            sandbox_policy=self.policy,
            process_runner=ok_runner,
            models_catalog=_synthetic_models_catalog(),
            drafter_slot_id="synthetic_drafter",
            checker_slot_id="synthetic_checker",
            http_transport=fake_http,
        )
        got = (
            result["status"],
            result["approval_required"],
            result["catalogs_mutated"],
            result["rolled_back"],
            result["changed_files"],
            len(result["attempts"]),
            result["checker_verdict"]["agreement_status"],
        )
        self.assertEqual(got, ("ready_for_approval", True, False, False, ["app.py"], 1, "agreed"))
        self.assertTrue(result["verification"]["passed"])
        self.assertTrue(result["checker_verdict"]["gates_passed"])
        self.assertEqual(len(seen_argvs), 2)
        self.assertIn("mprovenAI.harness.run_gates", seen_argvs[0])
        self.assertIn("unittest", seen_argvs[1])
        self.assertEqual((self.workspace / "app.py").read_text(encoding="utf-8"), "VALUE = 2\n")
        self.assertEqual(scan_payload_sensitive_data(result, check_pii=True), [])

    def test_self_repair_retry_loop_passes_redacted_failure_summary_to_attempt_two(self) -> None:
        """Attempt 1 gate/test failure rolls back and passes redacted summary to attempt 2."""
        received_contexts: list[dict[str, Any]] = []
        raw_secret = "nvapi-" + "A" * 32
        raw_email = "builder@example.com"

        def drafter(ctx: Mapping[str, Any]) -> Mapping[str, Any]:
            received_contexts.append(dict(ctx))
            val = "'broken'" if ctx["attempt"] == 1 else "42"
            return {
                "plan": f"Attempt {ctx['attempt']}",
                "patches": [{"path": "app.py", "content": f"VALUE = {val}\n"}],
            }

        def runner(
            argv: Sequence[str], _cwd: Path, _env: Mapping[str, str], _timeout: float
        ) -> SandboxProcessResult:
            if "broken" in (self.workspace / "app.py").read_text(encoding="utf-8"):
                if "run_gates" in " ".join(argv):
                    msg = f"HIT test_gate key={raw_secret} owner={raw_email}\n".encode()
                    return SandboxProcessResult(1, msg, b"", False)
                return SandboxProcessResult(1, b"", b"FAIL: test_value AssertionError\n", False)
            return SandboxProcessResult(0, b"PASS\n", b"", False)

        result = run_dogfood_builder_loop(
            "Ensure VALUE equals 42 in app.py.",
            self.workspace,
            drafter_callback=drafter,
            max_retries=2,
            sandbox_policy=self.policy,
            process_runner=runner,
            checker_loop_runner=_checker_reply("agreed", "Aligned cleanly."),
        )
        self.assertEqual(result["status"], "ready_for_approval")
        self.assertIs(result["approval_required"], True)
        self.assertIs(result["catalogs_mutated"], False)
        self.assertEqual(len(result["attempts"]), 2)
        self.assertIs(result["attempts"][0]["rolled_back"], True)
        self.assertIs(result["attempts"][1]["rolled_back"], False)
        self.assertEqual(received_contexts[0]["previous_failure_summary"], "")
        retry_hint = received_contexts[1]["previous_failure_summary"]
        self.assertIn("HIT test_gate", retry_hint)
        self.assertIn("[REDACTED]", retry_hint)
        self.assertIn("[REDACTED_PII]", retry_hint)
        self.assertNotIn(raw_secret, retry_hint)
        self.assertNotIn(raw_email, retry_hint)
        self.assertEqual((self.workspace / "app.py").read_text(encoding="utf-8"), "VALUE = 42\n")
        self.assertNotIn(raw_secret, json.dumps(result))
        self.assertNotIn(raw_email, json.dumps(result))
        self.assertEqual(scan_payload_sensitive_data(result, check_pii=True), [])

    def test_retry_cap_exhaustion_rolls_back_workspace_and_resolves_catalog_caps(self) -> None:
        """Exhausting catalog retry cap restores modified files and deletes created files/dirs."""
        self.assertEqual(
            resolve_dogfood_retry_cap(resilience_policy_id="schema_validation_retry"), 2
        )
        self.assertEqual(resolve_dogfood_retry_cap(harness_id="dev"), 2)
        self.assertEqual(resolve_dogfood_retry_cap(resilience_policy={"max_retries": 1}), 1)

        result = run_dogfood_builder_loop(
            "Attempt a multi-file change that fails verification.",
            self.workspace,
            drafter_callback=lambda ctx: {
                "plan": f"Attempt {ctx['attempt']}",
                "patches": [
                    {"path": "app.py", "content": f"VALUE = {ctx['attempt']}\n"},
                    {"path": "nested/new_mod.py", "content": "CREATED = True\n"},
                ],
            },
            resilience_policy={"max_retries": 1},
            sandbox_policy=self.policy,
            process_runner=lambda _a, _c, _e, _t: SandboxProcessResult(
                1, b"", b"ERROR: persistent test failure\n", False
            ),
        )
        self.assertEqual(result["status"], "exhausted")
        self.assertIs(result["rolled_back"], True)
        self.assertIs(result["approval_required"], True)
        self.assertIs(result["catalogs_mutated"], False)
        self.assertEqual(result["changed_files"], [])
        self.assertEqual(len(result["attempts"]), 2)
        self.assertIsNone(result["checker_verdict"])
        self.assertEqual((self.workspace / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")
        self.assertFalse((self.workspace / "nested" / "new_mod.py").exists())
        self.assertFalse((self.workspace / "nested").exists())

    def test_blocks_path_traversal_git_mutations_catalog_writes_and_symlink_escapes(self) -> None:
        """Path traversal, .git/ writes, protected catalogs, and symlinks fail closed cleanly."""
        blocked_targets = [
            "../outside/host.txt",
            str(self.outside / "host.txt"),
            ".git/config",
            ".GIT/HEAD",
            "sub/.git/hooks/pre-commit",
            "catalogs/models.json",
            "",
        ]
        for target in blocked_targets:
            res = run_dogfood_builder_loop(
                "Attempt unsafe write.",
                self.workspace,
                drafter_callback=_static_patch_drafter(target, "mutated\n"),
            )
            self.assertEqual(res["status"], "blocked", f"expected block for {target!r}")
            self.assertEqual(res["changed_files"], [])
            self.assertIs(res["approval_required"], True)
            self.assertIs(res["catalogs_mutated"], False)
            self.assertTrue(res["attempts"][0]["policy_violations"])

        self.assertEqual((self.outside / "host.txt").read_text(encoding="utf-8"), "host-data\n")
        self.assertEqual(
            (self.workspace / ".git" / "config").read_text(encoding="utf-8"), "[core]\n"
        )

        link_path = self.workspace / "escape_link"
        try:
            os.symlink(self.outside / "host.txt", link_path)
            created_symlink = True
        except OSError:
            created_symlink = False
        if created_symlink:
            applied = apply_patch_set(self.workspace, [{"path": "escape_link", "content": "x"}])
            self.assertFalse(applied.applied)
            self.assertTrue(applied.violations)

        orig_resolve = Path.resolve

        def fake_resolve(path_obj: Path, strict: bool = False) -> Path:
            if path_obj.name == "sim_link":
                return (self.outside / "host.txt").resolve()
            return orig_resolve(path_obj, strict=strict)

        with mock.patch.object(Path, "resolve", autospec=True, side_effect=fake_resolve):
            resolved, _rel, err = validate_patch_path(self.workspace, "sim_link")
            self.assertIsNone(resolved)
            assert err is not None
            self.assertIn("escapes workspace root", err)

    def test_checker_disagreement_block_catalog_drafter_and_redaction(self) -> None:
        """Checker disagreement surfaces cleanly, checker block rolls back, and secrets redact."""
        raw_groq = "gsk_" + "Z" * 30
        verif = run_dogfood_verification(
            self.workspace,
            sandbox_policy=self.policy,
            process_runner=lambda _a, _c, _e, _t: SandboxProcessResult(
                1, f"HIT leak {raw_groq} jane@example.com\n".encode(), b"", False
            ),
        )
        self.assertFalse(verif["passed"])
        self.assertNotIn(raw_groq, json.dumps(verif))
        self.assertNotIn("jane@example.com", json.dumps(verif))
        self.assertEqual(scan_payload_sensitive_data(verif, check_pii=True), [])

        disagreed = run_dogfood_builder_loop(
            "Draft via catalog model.",
            self.workspace,
            sandbox_policy=self.policy,
            process_runner=lambda _a, _c, _e, _t: SandboxProcessResult(0, b"OK\n", b"", False),
            models_catalog=_synthetic_models_catalog(),
            drafter_slot_id="synthetic_drafter",
            checker_slot_id="synthetic_checker",
            http_transport=lambda *_a: _mock_http_chat(
                json.dumps(
                    {"plan": "Set 9", "patches": [{"path": "app.py", "content": "VALUE = 9\n"}]}
                )
            ),
            checker_loop_runner=_checker_reply(
                "disagreement_flagged", f"Mismatch noted with {raw_groq}"
            ),
        )
        self.assertEqual(
            (disagreed["status"], disagreed["rolled_back"], disagreed["approval_required"]),
            ("disagreement_flagged", True, True),
        )
        self.assertNotIn(raw_groq, json.dumps(disagreed))
        self.assertEqual(scan_payload_sensitive_data(disagreed, check_pii=True), [])

        blocked = run_dogfood_builder_loop(
            "Rollback when checker blocks.",
            self.workspace,
            drafter_callback=_static_patch_drafter("app.py", "VALUE = 99\n"),
            sandbox_policy=self.policy,
            process_runner=lambda _a, _c, _e, _t: SandboxProcessResult(0, b"OK\n", b"", False),
            checker_loop_runner=_checker_reply("blocked", "Blocked by gate.", passed=False),
        )
        self.assertEqual(
            (blocked["status"], blocked["rolled_back"], blocked["changed_files"]),
            ("blocked", True, []),
        )
        self.assertEqual((self.workspace / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")
        self.assertFalse(rollback_workspace_snapshot(None))

    def test_roadmap_transition_size_caps_complexity_and_boundary_invariants(self) -> None:
        """Verify roadmap transition, <=350 module caps, <=10 McCabe, and boundary checks."""
        roadmap, rm_err = load_catalog_payload(Path("catalogs/roadmap.json"))
        completed, comp_err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        self.assertEqual((rm_err, comp_err), (None, None))
        assert isinstance(roadmap, Mapping) and isinstance(completed, Mapping)
        rm_schema = load_schema(Path("catalogs/schemas/roadmap.json"))
        done_schema = load_schema(Path("catalogs/schemas/roadmap_completed.json"))
        self.assertEqual(validate_payload(dict(roadmap), rm_schema), [])
        self.assertEqual(validate_payload(dict(completed), done_schema), [])
        open_by_id = {s["slice_id"]: s for s in roadmap["slices"]}
        done_by_id = {s["slice_id"]: s for s in completed["completed_slices"]}
        self.assertNotIn("sandboxed-tool-execution-boundary", open_by_id)
        archived = done_by_id["sandboxed-tool-execution-boundary"]
        self.assertEqual(
            (archived["status"], archived["pr_ref"], archived["merged_commit"]),
            ("completed", "#100", "783c693aec9ee4d043393e7220df25677a51f729"),
        )
        self.assertNotIn("autonomous-dogfood-builder-loop", open_by_id)
        done_dogfood = done_by_id["autonomous-dogfood-builder-loop"]
        self.assertEqual(
            (done_dogfood["status"], done_dogfood["pr_ref"], done_dogfood["merged_commit"]),
            ("completed", "#102", "4eb561c41b0e1a596b85faeffc6b74327f962e92"),
        )

        dogfood_modules = [
            Path("adapters/dogfood.py"),
            Path("adapters/dogfood_parts/__init__.py"),
            Path("adapters/dogfood_parts/patcher.py"),
            Path("adapters/dogfood_parts/verifier.py"),
            Path("adapters/dogfood_parts/loop.py"),
            Path("adapters/__init__.py"),
        ]
        for mod_path in dogfood_modules:
            source = mod_path.read_text(encoding="utf-8")
            self.assertLessEqual(len(source.splitlines()), 350, str(mod_path))
            tree = ast.parse(source)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    self.assertNotIn("subprocess", [a.name for a in node.names], str(mod_path))
                if isinstance(node, ast.ImportFrom):
                    self.assertNotEqual(node.module, "subprocess", str(mod_path))
        self.assertLessEqual(len(Path(__file__).read_text(encoding="utf-8").splitlines()), 400)
        self.assertEqual(complexity_cap_check(dogfood_modules, max_complexity=10), [])
        self.assertEqual(static_security_scan(dogfood_modules), [])
        self.assertEqual(module_boundary_check(), [])
        self.assertEqual(sandbox_boundary_check(Path(".")), [])


if __name__ == "__main__":
    unittest.main()
