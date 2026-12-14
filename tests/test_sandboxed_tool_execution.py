"""Unit and adversarial security tests for the workspace-confined sandbox boundary."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from unittest import mock

from adapters import (
    SandboxPolicy,
    SandboxProcessResult,
    build_sandbox_policy_from_catalog,
    build_scrubbed_env,
    resolve_confined_path,
    run_sandboxed_command,
    validate_sandbox_command,
)

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    module_boundary_check,
    static_security_scan,
)
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.runtime_policy import scan_payload_sensitive_data
from mprovenAI.harness.validate import load_schema, validate_payload


class SandboxedToolExecutionTests(unittest.TestCase):
    """Verify workspace confinement, env scrubbing, timeouts, redaction, and catalog invariants."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.workspace = self.root / "workspace"
        self.outside = self.root / "outside"
        self.workspace.mkdir()
        self.outside.mkdir()
        (self.workspace / "subdir").mkdir()
        (self.workspace / "subdir" / "note.txt").write_text("inside\n", encoding="utf-8")
        (self.outside / "secret.txt").write_text("outside\n", encoding="utf-8")
        self.policy = build_sandbox_policy_from_catalog(
            self.workspace,
            allowed_executables=(sys.executable,),
        )

    def test_catalog_driven_policy_and_valid_workspace_execution(self) -> None:
        """Catalog policy loads bounds dynamically and executes valid workspace commands cleanly."""
        self.assertEqual(self.policy.tool_id, "sandboxed_command_runner")
        self.assertEqual(self.policy.timeout_seconds, 30.0)
        self.assertEqual(self.policy.max_timeout_seconds, 120.0)
        self.assertEqual(self.policy.max_output_bytes, 16384)
        self.assertIn("PATH", self.policy.allowed_env_keys)
        self.assertNotIn("BW_SESSION", self.policy.allowed_env_keys)

        result = run_sandboxed_command(
            [sys.executable, "-c", "print('workspace-ok')"],
            self.policy,
            cwd="subdir",
            path_args=("subdir/note.txt",),
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["stdout"].strip(), "workspace-ok")
        self.assertEqual(result["stderr"], "")
        self.assertFalse(result["timed_out"])
        self.assertFalse(result["truncated"])
        self.assertEqual(result["policy_violations"], [])
        self.assertIs(result["catalogs_mutated"], False)
        self.assertEqual(Path(result["cwd"]).resolve(), (self.workspace / "subdir").resolve())
        self.assertGreaterEqual(result["duration_ms"], 0)

    def test_blocks_path_traversal_and_outside_cwd_or_path_args(self) -> None:
        """Parent traversal and out-of-workspace cwd, path_args, or positional args fail closed."""
        called = False

        def fail_if_called(
            _argv: object, _cwd: object, _env: object, _timeout: float
        ) -> SandboxProcessResult:
            nonlocal called
            called = True
            return SandboxProcessResult(0, b"", b"", False)

        cases: list[tuple[list[str], str | Path | None, tuple[str | Path, ...]]] = [
            ([sys.executable, "-c", "print(1)"], "..", ()),
            ([sys.executable, "-c", "print(1)"], "../outside", ()),
            ([sys.executable, "-c", "print(1)"], self.outside, ()),
            ([sys.executable, "-c", "print(1)"], None, ("../outside/secret.txt",)),
            ([sys.executable, "-c", "print(1)"], None, (self.outside / "secret.txt",)),
            ([sys.executable, "../outside/secret.txt"], None, ()),
            ([sys.executable, str(self.outside / "secret.txt")], None, ()),
        ]
        for argv, cwd, path_args in cases:
            res = run_sandboxed_command(
                argv,
                self.policy,
                cwd=cwd,
                path_args=path_args,
                process_runner=fail_if_called,
            )
            self.assertEqual(res["status"], "blocked", f"expected block for {argv}, {cwd}")
            self.assertIsNone(res["returncode"])
            self.assertTrue(res["policy_violations"])
            self.assertIs(res["catalogs_mutated"], False)
        self.assertFalse(called)

    def test_blocks_symlink_escape_outside_workspace(self) -> None:
        """Symlinks inside workspace pointing outside workspace root fail closed."""
        link_path = self.workspace / "escape_link"
        created_real_symlink = False
        try:
            os.symlink(self.outside, link_path, target_is_directory=True)
            created_real_symlink = True
        except OSError:
            created_real_symlink = False

        if created_real_symlink:
            res_cwd = run_sandboxed_command(
                [sys.executable, "-c", "print(1)"],
                self.policy,
                cwd="escape_link",
            )
            self.assertEqual(res_cwd["status"], "blocked")
            self.assertTrue(res_cwd["policy_violations"])
            res_arg = run_sandboxed_command(
                [sys.executable, "escape_link"],
                self.policy,
            )
            self.assertEqual(res_arg["status"], "blocked")
            self.assertTrue(res_arg["policy_violations"])

        # Deterministic simulated symlink escape check guaranteed across all OS privilege levels.
        fake_link = self.workspace / "simulated_escape"
        orig_resolve = Path.resolve

        def fake_resolve(path_obj: Path, strict: bool = False) -> Path:
            if path_obj.name == "simulated_escape":
                return self.outside.resolve()
            return orig_resolve(path_obj, strict=strict)

        with mock.patch.object(Path, "resolve", autospec=True, side_effect=fake_resolve):
            resolved, err = resolve_confined_path(
                self.workspace,
                fake_link,
                label="path_args[0]",
            )
            self.assertIsNone(resolved)
            assert err is not None
            self.assertIn("escapes workspace root", err)

    def test_blocks_disallowed_executables_and_shell_injection_payloads(self) -> None:
        """Disallowed binaries, empty commands, and shell metacharacters fail closed."""
        bad_argvs: list[object] = [
            [],
            f"{sys.executable} -c print(1)",
            ["cmd", "/c", "echo hi"],
            ["/bin/sh", "-c", "echo hi"],
            [sys.executable, "-c", "print(1); print(2)"],
            [sys.executable, "-c", "print(1) && echo pwn"],
            [sys.executable, "-c", "print(1) | cat"],
            [sys.executable, "-c", "print(`id`)"],
            [sys.executable, "-c", "print($(id))"],
            [sys.executable, "-c", "print(1)\x00evil"],
            [sys.executable, "-c", "print(1)\nprint(2)"],
        ]
        for bad in bad_argvs:
            res = run_sandboxed_command(bad, self.policy)  # type: ignore[arg-type]
            self.assertEqual(res["status"], "blocked", f"expected blocked for {bad!r}")
            self.assertTrue(res["policy_violations"])
            self.assertIsNone(res["returncode"])
            self.assertIs(res["catalogs_mutated"], False)

        empty_allowlist = SandboxPolicy(
            workspace_root=self.workspace,
            allowed_executables=(),
        )
        blocked = validate_sandbox_command([sys.executable, "-c", "print(1)"], empty_allowlist)
        self.assertFalse(blocked.allowed)
        self.assertTrue(blocked.violations)

    def test_ambient_secret_environment_isolation(self) -> None:
        """Injected secret env vars stay absent from the child process environment."""
        ambient = dict(os.environ)
        ambient.update(
            {
                "BW_SESSION": "synthetic-bitwarden-session-token",
                "MPROVENAI_SECRET_WORKSPACE_DEMO": "synthetic-mproven-secret",
                "DEMO_API_KEY": "synthetic-api-key",
                "DEMO_TOKEN": "synthetic-bearer-token",
            }
        )
        scrubbed = build_scrubbed_env(
            self.policy,
            source_env=ambient,
            extra_env={
                "BW_SESSION": "attempted-override",
                "MPROVENAI_SECRET_EXTRA": "attempted-smuggle",
                "PYTHONUTF8": "1",
            },
        )
        for forbidden_key in (
            "BW_SESSION",
            "MPROVENAI_SECRET_WORKSPACE_DEMO",
            "MPROVENAI_SECRET_EXTRA",
            "DEMO_API_KEY",
            "DEMO_TOKEN",
        ):
            self.assertNotIn(forbidden_key, scrubbed)
        self.assertEqual(scrubbed.get("PYTHONUTF8"), "1")

        probe_code = (
            "print(__import__('json').dumps("
            "{k: (k in __import__('os').environ) for k in "
            "['BW_SESSION','MPROVENAI_SECRET_WORKSPACE_DEMO','DEMO_API_KEY','DEMO_TOKEN']}))"
        )
        res = run_sandboxed_command(
            [sys.executable, "-c", probe_code],
            self.policy,
            source_env=ambient,
            extra_env={"BW_SESSION": "smuggle-attempt"},
        )
        self.assertEqual(res["status"], "ok")
        observed = json.loads(res["stdout"])
        self.assertEqual(
            observed,
            {
                "BW_SESSION": False,
                "MPROVENAI_SECRET_WORKSPACE_DEMO": False,
                "DEMO_API_KEY": False,
                "DEMO_TOKEN": False,
            },
        )

    def test_hard_timeout_enforcement_and_output_truncation(self) -> None:
        """Long-running processes terminate on timeout and oversized output truncates cleanly."""
        timed = run_sandboxed_command(
            [sys.executable, "-c", "__import__('time').sleep(5)"],
            self.policy,
            timeout_seconds=0.25,
        )
        self.assertEqual(timed["status"], "timeout")
        self.assertTrue(timed["timed_out"])
        self.assertIsNone(timed["returncode"])
        self.assertLess(timed["duration_ms"], 4500)
        self.assertIs(timed["catalogs_mutated"], False)

        capped_val = validate_sandbox_command(
            [sys.executable, "-c", "print(1)"],
            self.policy,
            timeout_seconds=9999.0,
        )
        self.assertTrue(capped_val.allowed)
        self.assertEqual(capped_val.effective_timeout_seconds, self.policy.max_timeout_seconds)

        small_policy = SandboxPolicy(
            workspace_root=self.workspace,
            allowed_executables=(sys.executable,),
            max_output_bytes=128,
        )
        trunc = run_sandboxed_command(
            [sys.executable, "-c", "print('X' * 2048)"],
            small_policy,
        )
        self.assertEqual(trunc["status"], "ok")
        self.assertTrue(trunc["truncated"])
        self.assertLessEqual(len(trunc["stdout"].encode("utf-8")), 128)

    def test_redacts_secrets_and_pii_in_child_stdout_and_stderr(self) -> None:
        """Child stdout and stderr credentials and PII redact cleanly across all result fields."""
        emit_code = (
            "print('key=nvapi-' + 'A' * 30 + ' mail=alice@example.com')"
            " or __import__('sys').stderr.write('err=gsk_' + 'B' * 30 + '\\n')"
        )
        res = run_sandboxed_command([sys.executable, "-c", emit_code], self.policy)
        self.assertEqual(res["status"], "ok")
        self.assertIn("[REDACTED]", res["stdout"])
        self.assertIn("[REDACTED_PII]", res["stdout"])
        self.assertIn("[REDACTED]", res["stderr"])
        self.assertNotIn("A" * 30, res["stdout"])
        self.assertNotIn("B" * 30, res["stderr"])
        self.assertNotIn("alice@example.com", res["stdout"])
        self.assertEqual(scan_payload_sensitive_data(res, check_pii=True), [])

    def test_roadmap_archival_tools_shard_and_module_invariants(self) -> None:
        """Verify roadmap archival, in_progress status, tools shard, line caps, and security."""
        roadmap, rm_err = load_catalog_payload(Path("catalogs/roadmap.json"))
        completed, comp_err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        tools_cat, tools_err = load_catalog_payload(Path("catalogs/tools.json"))
        self.assertIsNone(rm_err)
        self.assertIsNone(comp_err)
        self.assertIsNone(tools_err)
        assert isinstance(roadmap, Mapping)
        assert isinstance(completed, Mapping)
        assert isinstance(tools_cat, Mapping)

        self.assertEqual(
            validate_payload(dict(roadmap), load_schema(Path("catalogs/schemas/roadmap.json"))),
            [],
        )
        self.assertEqual(
            validate_payload(
                dict(completed),
                load_schema(Path("catalogs/schemas/roadmap_completed.json")),
            ),
            [],
        )
        self.assertEqual(
            validate_payload(dict(tools_cat), load_schema(Path("catalogs/schemas/tools.json"))),
            [],
        )

        open_by_id = {s["slice_id"]: s for s in roadmap["slices"]}
        done_by_id = {s["slice_id"]: s for s in completed["completed_slices"]}
        self.assertEqual(set(open_by_id).intersection(set(done_by_id)), set())
        self.assertNotIn("live-multimodel-drafter-checker-loop", open_by_id)
        archived = done_by_id["live-multimodel-drafter-checker-loop"]
        self.assertEqual(archived["status"], "completed")
        self.assertEqual(archived["pr_ref"], "#98")
        self.assertEqual(archived["merged_commit"], "c5ef7150576ad640f54e3f53294c5405595a1cc6")
        self.assertNotIn("sandboxed-tool-execution-boundary", open_by_id)
        sandbox_archived = done_by_id["sandboxed-tool-execution-boundary"]
        self.assertEqual(sandbox_archived["status"], "completed")
        self.assertEqual(sandbox_archived["pr_ref"], "#100")
        self.assertEqual(
            sandbox_archived["merged_commit"],
            "783c693aec9ee4d043393e7220df25677a51f729",
        )

        tools_by_id = {t["tool_id"]: t for t in tools_cat["tools"]}
        runner_tool = tools_by_id["sandboxed_command_runner"]
        self.assertEqual(runner_tool["category"], "sandbox_isolation")
        self.assertEqual(runner_tool["status"], "active")
        self.assertEqual(negative_framing_detector(runner_tool["description"]), [])
        self.assertEqual(stateful_drift_detector(runner_tool["description"]), [])

        for shard in sorted(Path("catalogs/tools").glob("*.json")):
            self.assertLess(len(shard.read_text(encoding="utf-8").splitlines()), 600, str(shard))

        sandbox_paths = [
            Path("adapters/sandbox.py"),
            Path("adapters/sandbox_parts/__init__.py"),
            Path("adapters/sandbox_parts/catalog_policy.py"),
            Path("adapters/sandbox_parts/policy.py"),
            Path("adapters/sandbox_parts/runner.py"),
        ]
        for mod_path in sandbox_paths:
            self.assertLessEqual(
                len(mod_path.read_text(encoding="utf-8").splitlines()),
                350,
                str(mod_path),
            )
        self.assertLessEqual(len(Path(__file__).read_text(encoding="utf-8").splitlines()), 400)
        self.assertEqual(module_boundary_check(), [])
        self.assertEqual(complexity_cap_check(sandbox_paths, max_complexity=10), [])
        self.assertEqual(static_security_scan(sandbox_paths), [])


if __name__ == "__main__":
    unittest.main()
