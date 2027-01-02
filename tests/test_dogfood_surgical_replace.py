"""Deterministic tests for surgical replace patching, --skip-tests CLI, and archival."""

from __future__ import annotations

import ast
import io
import json
import sys
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from adapters import (
    PatchOperation,
    SandboxProcessResult,
    apply_patch_set,
    build_dogfood_sandbox_policy,
    normalize_patch_operations,
    rollback_workspace_snapshot,
    run_dogfood_builder_loop,
)
from adapters.dogfood import VALID_PATCH_ACTIONS
from adapters.dogfood import main as dogfood_cli_main
from adapters.dogfood_parts.context import _DRAFTER_INSTRUCTION

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    module_boundary_check,
    module_size_cap_check,
    sandbox_boundary_check,
    static_security_scan,
)
from mprovenAI.harness.runtime_policy import scan_payload_sensitive_data

TOUCHED_MODULE_LINE_TARGET = 400


def _agreed_checker(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    """Stub cross-model checker reporting clean agreement."""
    return {
        "status": "ok",
        "agreement_status": "agreed",
        "agreement_summary": "Surgical replace diff aligns cleanly with the slice goal.",
        "gates": {"passed": True},
        "routing": {"checker": {"model_id": "synthetic_checker"}},
        "metrics": {"attempted_models": ["synthetic_checker"]},
    }


def _rep(path: str, old_text: Any, new_text: Any) -> dict[str, Any]:
    """Build one surgical replace patch mapping."""
    return {"path": path, "action": "replace", "old_text": old_text, "new_text": new_text}


class DogfoodSurgicalReplaceAndSkipTests(unittest.TestCase):
    """Verify surgical replace patching, retry self-repair, --skip-tests, and invariants."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.workspace = Path(self._tmp.name) / "workspace"
        (self.workspace / ".git").mkdir(parents=True)
        (self.workspace / ".git" / "config").write_text("[core]\n", encoding="utf-8")
        (self.workspace / "catalogs").mkdir()
        (self.workspace / "catalogs" / "models.json").write_text("{}\n", encoding="utf-8")
        self.sample_text = (
            "HEADER = 'keep'\ndef compute(x: int) -> int:\n    return x + 1\nFOOTER = 'stay'\n"
        )
        (self.workspace / "app.py").write_text(self.sample_text, encoding="utf-8")
        self.policy = build_dogfood_sandbox_policy(self.workspace, python_executable=sys.executable)

    def test_surgical_replace_happy_path_preserves_surrounding_lines_and_diff(self) -> None:
        """Surgical replace edits only the matched hunk, renders a diff, and rolls back cleanly."""
        self.assertEqual(VALID_PATCH_ACTIONS, frozenset({"write", "replace", "delete"}))
        old_hunk = "def compute(x: int) -> int:\n    return x + 1\n"
        new_hunk = "def compute(x: int) -> int:\n    return x + 2\n"
        res = apply_patch_set(self.workspace, [_rep("app.py", old_hunk, new_hunk)])
        self.assertTrue(res.applied)
        self.assertEqual((res.changed_files, res.violations), (("app.py",), ()))
        updated = (self.workspace / "app.py").read_text(encoding="utf-8")
        self.assertEqual(updated, f"HEADER = 'keep'\n{new_hunk}FOOTER = 'stay'\n")
        for needle in ("--- a/app.py", "+++ b/app.py", "-    return x + 1", "+    return x + 2"):
            self.assertIn(needle, res.diff_summary)
        self.assertNotIn("-HEADER", res.diff_summary)
        self.assertNotIn("-FOOTER", res.diff_summary)
        self.assertTrue(rollback_workspace_snapshot(res.snapshot))
        self.assertEqual((self.workspace / "app.py").read_text(encoding="utf-8"), self.sample_text)

    def test_surgical_replace_fails_closed_without_disk_mutation(self) -> None:
        """Missing anchor, multi-match, missing file, bad UTF-8, and boundaries fail closed."""
        (self.workspace / "dup.py").write_text("x = 1\ny = 2\nx = 1\n", encoding="utf-8")
        (self.workspace / "bin.dat").write_bytes(b"\xff\xfe\x00\x81")
        cases: list[tuple[list[dict[str, Any]], str, bool]] = [
            ([_rep("app.py", "MISSING", "Z")], "matched 0 times", True),
            ([_rep("dup.py", "x = 1", "x = 9")], "matched 2 times", True),
            ([_rep("absent.py", "a", "b")], "target file missing", True),
            ([_rep("bin.dat", "a", "b")], "unreadable as UTF-8", True),
            ([_rep("app.py", "", "b")], "non-empty string old_text", False),
            ([_rep("app.py", "HEADER", 123)], "string new_text", False),
            ([_rep(".git/config", "core", "x")], "protected", False),
            ([_rep("catalogs/models.json", "{}", '{"a": 1}')], "catalog mutations", False),
        ]
        for ops, expected_substr, expected_retryable in cases:
            result = apply_patch_set(self.workspace, ops)
            self.assertFalse(result.applied, f"expected failure for {ops!r}")
            self.assertIs(result.retryable, expected_retryable, f"retryable mismatch for {ops!r}")
            self.assertTrue(
                any(expected_substr in v for v in result.violations),
                f"expected {expected_substr!r} in {result.violations!r}",
            )

        self.assertEqual((self.workspace / "app.py").read_text(encoding="utf-8"), self.sample_text)
        self.assertEqual(
            (self.workspace / "dup.py").read_text(encoding="utf-8"), "x = 1\ny = 2\nx = 1\n"
        )
        self.assertFalse((self.workspace / "absent.py").exists())
        self.assertEqual(
            (self.workspace / ".git" / "config").read_text(encoding="utf-8"), "[core]\n"
        )
        self.assertEqual(
            (self.workspace / "catalogs" / "models.json").read_text(encoding="utf-8"), "{}\n"
        )
        norm_ops, norm_errs = normalize_patch_operations(
            [PatchOperation(path="app.py", action="replace", old_text="HEADER", new_text="HDR")]
        )
        self.assertEqual((norm_errs, norm_ops[0].action), ((), "replace"))

    def test_self_repair_retry_recovers_from_ambiguous_old_text_anchor(self) -> None:
        """Attempt 1 ambiguous replace feeds back violation; attempt 2 succeeds cleanly."""
        (self.workspace / "multi.py").write_text(
            "def first() -> int:\n    return 1\n\ndef second() -> int:\n    return 1\n",
            encoding="utf-8",
        )
        seen_contexts: list[dict[str, Any]] = []

        def drafter(ctx: Mapping[str, Any]) -> Mapping[str, Any]:
            seen_contexts.append(dict(ctx))
            if ctx["attempt"] == 1:
                return {
                    "plan": "Short anchor",
                    "patches": [_rep("multi.py", "return 1", "return 2")],
                }
            old_hunk = "def second() -> int:\n    return 1\n"
            new_hunk = "def second() -> int:\n    return 2\n"
            return {"plan": "Unique anchor", "patches": [_rep("multi.py", old_hunk, new_hunk)]}

        result = run_dogfood_builder_loop(
            "Update second() in multi.py to return 2.",
            self.workspace,
            drafter_callback=drafter,
            max_retries=2,
            sandbox_policy=self.policy,
            process_runner=lambda _a, _c, _e, _t: SandboxProcessResult(0, b"PASS\n", b"", False),
            checker_loop_runner=_agreed_checker,
        )
        self.assertEqual((result["status"], len(result["attempts"])), ("ready_for_approval", 2))
        self.assertIs(result["attempts"][0]["patch_applied"], False)
        self.assertIn("matched 2 times", seen_contexts[1]["previous_failure_summary"])
        self.assertIs(result["attempts"][1]["patch_applied"], True)
        self.assertEqual(
            (self.workspace / "multi.py").read_text(encoding="utf-8"),
            "def first() -> int:\n    return 1\n\ndef second() -> int:\n    return 2\n",
        )
        for token in ("replace", "old_text", "new_text", "write"):
            self.assertIn(token, _DRAFTER_INSTRUCTION)
        self.assertEqual(scan_payload_sensitive_data(result, check_pii=True), [])

    def test_cli_skip_tests_forwards_flag_and_runs_gates_without_unittest(self) -> None:
        """CLI --skip-tests forwards run_tests_enabled=False and executes only run_gates."""
        captured_kwargs: list[dict[str, Any]] = []
        seen_argvs: list[tuple[str, ...]] = []

        def fake_sandbox_runner(
            argv: Sequence[str], _cwd: Path, _env: Mapping[str, str], _timeout: float
        ) -> SandboxProcessResult:
            seen_argvs.append(tuple(argv))
            return SandboxProcessResult(0, b"PASS all active gates\n", b"", False)

        def bridge_loop(task: str, workspace: str, **kwargs: Any) -> dict[str, Any]:
            captured_kwargs.append(dict(kwargs))
            return run_dogfood_builder_loop(
                task,
                workspace,
                drafter_callback=lambda _ctx: {
                    "plan": "Update header",
                    "patches": [_rep("app.py", "HEADER = 'keep'", "HEADER = 'updated'")],
                },
                sandbox_policy=self.policy,
                process_runner=fake_sandbox_runner,
                checker_loop_runner=_agreed_checker,
                **kwargs,
            )

        buf = io.StringIO()
        argv = [
            "--task",
            "Docs header edit",
            "--workspace",
            str(self.workspace),
            "--skip-tests",
            "--json",
        ]
        with redirect_stdout(buf):
            exit_code = dogfood_cli_main(argv, loop_runner=bridge_loop)
        self.assertEqual(exit_code, 0)
        self.assertEqual(
            captured_kwargs[0].get("verification_options"), {"run_tests_enabled": False}
        )
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["status"], "ready_for_approval")
        self.assertEqual(list(parsed["verification"]["checks"].keys()), ["gates"])
        self.assertEqual(len(seen_argvs), 1)
        self.assertIn("mprovenAI.harness.run_gates", seen_argvs[0])
        self.assertNotIn("unittest", " ".join(seen_argvs[0][1:]))

    def test_size_complexity_boundary_and_roadmap_archival_invariants(self) -> None:
        """Verify catalog-driven caps, complexity_cap (400-line) target, and roadmap archival."""
        touched = [
            Path("adapters/dogfood_parts/patch_ops.py"),
            Path("adapters/dogfood_parts/patcher.py"),
            Path("adapters/dogfood_parts/context.py"),
            Path("adapters/dogfood_parts/cli.py"),
            Path("adapters/dogfood_parts/loop.py"),
            Path("adapters/dogfood_parts/__init__.py"),
            Path("adapters/dogfood.py"),
        ]
        gates_cat, err = load_catalog_payload(Path("catalogs/gates.json"))
        self.assertIsNone(err)
        assert isinstance(gates_cat, Mapping)
        complexity_gate = next(
            gate for gate in gates_cat["gates"] if gate.get("check_id") == "complexity_cap"
        )
        max_lines = int(complexity_gate["max_file_lines"])
        self.assertNotIn("grandfathered_line_caps", complexity_gate)
        self.assertEqual(module_size_cap_check(touched, max_lines, base_dir=Path(".")), [])
        self.assertEqual(complexity_cap_check(touched, max_complexity=10), [])
        for path in (*touched, Path(__file__)):
            line_count = len(path.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(line_count, TOUCHED_MODULE_LINE_TARGET, str(path))
            if path == Path(__file__):
                continue
            source = path.read_text(encoding="utf-8")
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.Import):
                    self.assertNotIn("subprocess", [a.name for a in node.names], str(path))
                if isinstance(node, ast.ImportFrom):
                    self.assertNotEqual(node.module, "subprocess", str(path))
        self.assertEqual(static_security_scan(touched), [])
        self.assertEqual(module_boundary_check(), [])
        self.assertEqual(sandbox_boundary_check(Path(".")), [])

        rm, rm_err = load_catalog_payload(Path("catalogs/roadmap.json"))
        comp, comp_err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        self.assertEqual((rm_err, comp_err), (None, None))
        assert isinstance(rm, Mapping) and isinstance(comp, Mapping)
        slug = "autonomous-dogfood-builder-loop"
        self.assertNotIn(slug, {s["slice_id"] for s in rm["slices"]})
        done = next(s for s in comp["completed_slices"] if s["slice_id"] == slug)
        self.assertEqual(
            (done["status"], done["branch_name"], done["pr_ref"], done["merged_commit"]),
            (
                "completed",
                "feat/autonomous-dogfood-builder-cli-and-live-smoke",
                "#102",
                "4eb561c41b0e1a596b85faeffc6b74327f962e92",
            ),
        )
        self.assertIn("MPROVENAI_RUN_LIVE_DOGFOOD_SMOKE=1", done.get("notes", ""))


if __name__ == "__main__":
    unittest.main()
