"""Tests for AST repo map, symbol slicing, Issue #253 fixes, and Issue #255 accounting."""

from __future__ import annotations

import ast
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from adapters.drain.execution.budget_ledger import SessionBudgetLedger
from adapters.drain.execution.funnel import DrainWaveState
from adapters.drain.execution.outcomes import DrainOutcome
from adapters.drain.planning.preflight import summarize_calibrate_runs, summarize_funnel_runs
from adapters.eval_parts.faults.metric_builders import (
    build_checker_unavailable_metric,
    build_skipped_cooling_metric,
)
from adapters.eval_parts.scoring.digest import (
    derive_actionable_recommendations,
    summarize_sweep_results,
)
from adapters.sandbox import (
    UNTRUSTED_DATA_BEGIN_PREFIX,
    UNTRUSTED_DATA_END_PREFIX,
    build_workspace_ast_repo_map,
    list_workspace_file_symbols,
    read_workspace_symbol,
)

from mprovenAI.harness.architecture_checks.adapter_layer_dag import (
    adapter_layer_dag_check,
    analyze_adapter_import_graph,
)
from mprovenAI.harness.code_checks import (
    PROJECTION_RESTRICTED_STDLIB,
    module_boundary_check,
    sandbox_boundary_check,
)
from mprovenAI.projection import (
    build_ast_repo_map,
    list_file_symbols,
    project_context,
    read_symbol,
    render_ast_repo_map,
)

_SAMPLE_MODULE = '''"""Sample synthetic module."""

from collections.abc import Mapping
import math

__all__ = ["SynthService", "run_async_job"]


class BaseRunner:
    """Base runner contract."""

    def ping(self) -> str:
        """Return readiness marker."""
        return "ok"


class SynthService(BaseRunner):
    """Service class coordinating synthetic work."""

    @staticmethod
    def compute(value: int) -> int:
        """Double the input value."""
        return int(math.fabs(value)) * 2

    async def fetch(self, payload: Mapping[str, str]) -> str:
        """Return normalized status string."""
        return str(payload.get("status", "ready"))


async def run_async_job(name: str, count: int = 1) -> list[str]:
    """Produce deterministic job labels."""
    return [f"{name}:{idx}" for idx in range(count)]
'''


class AstRepoMapAndSymbolSlicingTests(unittest.TestCase):
    """Verify pure AST repo map, symbol slicing, projection integration, and purity."""

    def test_ast_repo_map_extracts_classes_async_methods_exports_and_handles_syntax_errors(
        self,
    ) -> None:
        sources = {
            "pkg/service.py": _SAMPLE_MODULE,
            "pkg/broken.py": "def invalid(:\n    pass\n",
            "pkg/helper.py": "def helper(x: str) -> str:\n    return x.strip()\n",
        }
        repo_map = build_ast_repo_map(
            sources,
            focus_paths=("pkg/helper.py",),
            focus_symbols=("SynthService.fetch",),
        )
        paths_order = [entry["path"] for entry in repo_map["files"]]
        self.assertEqual(paths_order, ["pkg/helper.py", "pkg/service.py", "pkg/broken.py"])

        svc = next(e for e in repo_map["files"] if e["path"] == "pkg/service.py")
        self.assertEqual(svc["exports"], ["SynthService", "run_async_job"])
        self.assertIn("import math", svc["imports"])
        cls_names = [c["name"] for c in svc["classes"]]
        self.assertEqual(cls_names, ["BaseRunner", "SynthService"])
        svc_cls = next(c for c in svc["classes"] if c["name"] == "SynthService")
        self.assertEqual(svc_cls["bases"], ["BaseRunner"])
        meth_map = {m["qualified_name"]: m for m in svc_cls["methods"]}
        self.assertIn("SynthService.compute", meth_map)
        self.assertEqual(meth_map["SynthService.compute"]["decorators"], ["staticmethod"])
        self.assertTrue(meth_map["SynthService.fetch"]["is_async"])
        self.assertIn("-> str", meth_map["SynthService.fetch"]["signature"])
        self.assertEqual(svc["functions"][0]["qualified_name"], "run_async_job")
        self.assertTrue(svc["functions"][0]["is_async"])

        broken = next(e for e in repo_map["files"] if e["path"] == "pkg/broken.py")
        self.assertTrue(broken["syntax_error"])

        rendered = render_ast_repo_map(repo_map)
        self.assertIn("# pkg/service.py", rendered)
        self.assertIn("async def SynthService.fetch", rendered)
        self.assertIn("syntax_error", rendered)

    def test_ast_repo_map_respects_deterministic_max_chars_budget(self) -> None:
        sources = {
            f"mod/file_{idx:02d}.py": f"def fn_{idx}(x: int) -> int:\n    return x + {idx}\n"
            for idx in range(12)
        }
        first = build_ast_repo_map(sources, max_chars=260, focus_paths=("mod/file_09.py",))
        second = build_ast_repo_map(sources, max_chars=260, focus_paths=("mod/file_09.py",))
        self.assertEqual(first, second)
        self.assertTrue(first["truncated"])
        self.assertTrue(first["omitted_files"])
        self.assertEqual(first["files"][0]["path"], "mod/file_09.py")
        rendered = render_ast_repo_map(first)
        self.assertLessEqual(len(rendered), 260)

    def test_symbol_slicer_reads_qualified_methods_and_suggests_missing_symbols(self) -> None:
        listed = list_file_symbols(_SAMPLE_MODULE, path="pkg/service.py")
        qual_names = [s["qualified_name"] for s in listed]
        self.assertIn("SynthService.compute", qual_names)
        self.assertIn("SynthService.fetch", qual_names)
        self.assertIn("run_async_job", qual_names)

        sliced = read_symbol(
            _SAMPLE_MODULE,
            "SynthService.compute",
            path="pkg/service.py",
            include_imports=True,
            context_lines=1,
        )
        self.assertTrue(sliced["found"])
        self.assertEqual(sliced["symbol_kind"], "method")
        self.assertIn("import math", sliced["imports_block"])
        self.assertIn("@staticmethod", sliced["snippet"])
        self.assertIn("def compute(value: int) -> int:", sliced["snippet"])
        self.assertLessEqual(sliced["slice_start_line"], sliced["start_line"])

        missing = read_symbol(_SAMPLE_MODULE, "SynthService.compu", path="pkg/service.py")
        self.assertFalse(missing["found"])
        self.assertIn("SynthService.compute", missing["suggestions"])
        self.assertIn("run_async_job", missing["available_symbols"])

        bad = read_symbol("def bad(:\n    pass\n", "bad", path="pkg/bad.py")
        self.assertFalse(bad["found"])
        self.assertIn("syntax_error", str(bad["error"]))

    def test_project_context_accepts_optional_repo_map_and_symbol_slices_purely(self) -> None:
        baseline = project_context({"phase": "BUILD"}, "edit")
        self.assertEqual(baseline, "Step: edit. Phase: BUILD.")

        enriched = project_context(
            {"phase": "BUILD"},
            "edit",
            repo_map="# pkg/a.py [L1-L5]\ndef foo() -> None [L1-L2]",
            symbol_slices=("   1: def foo() -> None:\n   2:     pass",),
        )
        self.assertIn("Repo Map:", enriched)
        self.assertIn("# pkg/a.py", enriched)
        self.assertIn("Symbol Slices:", enriched)
        self.assertIn("def foo() -> None:", enriched)

    def test_projection_package_maintains_strict_import_purity(self) -> None:
        self.assertEqual(module_boundary_check(Path(".")), [])
        for py_file in sorted(Path("src/mprovenAI/projection").glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        root = alias.name.split(".", 1)[0]
                        self.assertNotIn(root, PROJECTION_RESTRICTED_STDLIB, str(py_file))
                        self.assertNotIn(root, {"adapters", "skills"}, str(py_file))
                elif isinstance(node, ast.ImportFrom) and node.module:
                    root = node.module.split(".", 1)[0]
                    self.assertNotIn(root, PROJECTION_RESTRICTED_STDLIB, str(py_file))
                    self.assertFalse(node.module.startswith("mprovenAI.harness"), str(py_file))
                    self.assertNotIn(root, {"adapters", "skills"}, str(py_file))


class ConfinedWorkspaceAstToolsTests(unittest.TestCase):
    """Verify workspace-confined AST wrappers reject escapes/symlinks and redact output."""

    def test_confined_wrappers_block_traversal_git_and_symlinks_and_redact_secrets(self) -> None:
        synth_secret = "sk-" + "9" * 32
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            (ws / ".git").mkdir(parents=True)
            (ws / ".git" / "hooks.py").write_text("def hidden() -> None:\n    pass\n", "utf-8")
            (ws / "pkg").mkdir()
            (ws / "pkg" / "mod.py").write_text(
                f'TOKEN = "{synth_secret}"\n\ndef greet(name: str) -> str:\n    return name\n',
                encoding="utf-8",
            )
            outside = Path(tmp) / "outside.py"
            outside.write_text("def leaked() -> int:\n    return 1\n", encoding="utf-8")

            map_res = build_workspace_ast_repo_map(ws, max_chars=2000)
            self.assertTrue(map_res["passed"])
            self.assertFalse(map_res["catalogs_mutated"])
            self.assertIn(UNTRUSTED_DATA_BEGIN_PREFIX, map_res["wrapped_output"])
            self.assertIn(UNTRUSTED_DATA_END_PREFIX, map_res["wrapped_output"])
            self.assertNotIn(".git/hooks.py", map_res["rendered_map"])
            self.assertNotIn(synth_secret, str(map_res))

            sym_res = read_workspace_symbol(ws, "pkg/mod.py", "greet", context_lines=2)
            self.assertTrue(sym_res["passed"])
            self.assertIn(UNTRUSTED_DATA_BEGIN_PREFIX, sym_res["wrapped_output"])
            self.assertNotIn(synth_secret, str(sym_res))

            listed = list_workspace_file_symbols(ws, "pkg/mod.py")
            self.assertTrue(listed["passed"])
            self.assertEqual([s["name"] for s in listed["symbols"]], ["greet"])

            trav = read_workspace_symbol(ws, "../outside.py", "leaked")
            self.assertFalse(trav["passed"])
            self.assertEqual(trav["status"], "blocked")

            git_read = read_workspace_symbol(ws, ".git/hooks.py", "hidden")
            self.assertFalse(git_read["passed"])
            self.assertEqual(git_read["status"], "blocked")

            link_path = ws / "pkg" / "escape_link.py"
            created_real_symlink = False
            try:
                os.symlink(outside, link_path)
                created_real_symlink = True
            except OSError:
                created_real_symlink = False
            if created_real_symlink:
                sym_blocked = read_workspace_symbol(ws, "pkg/escape_link.py", "leaked")
                self.assertFalse(sym_blocked["passed"])
                self.assertEqual(sym_blocked["status"], "blocked")
            else:
                orig_is_symlink = Path.is_symlink

                def _fake_symlink(self_path: Path) -> bool:
                    if self_path.name == "mod.py":
                        return True
                    return orig_is_symlink(self_path)

                with patch.object(Path, "is_symlink", _fake_symlink):
                    sym_blocked = read_workspace_symbol(ws, "pkg/mod.py", "greet")
                self.assertFalse(sym_blocked["passed"])
                self.assertIn("symlink", " ".join(sym_blocked["violations"]))

        self.assertEqual(sandbox_boundary_check(Path(".")), [])


class Issue253TacticalHardeningTests(unittest.TestCase):
    """Verify Issue #253 relative DAG imports, HANDOFF structure, and retired <=350 caps."""

    def test_adapter_layer_dag_gate_blocks_relative_upward_imports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "adapters" / "synth_low").mkdir(parents=True)
            (root / "adapters" / "synth_high").mkdir(parents=True)
            (root / "adapters" / "synth_low" / "helper.py").write_text("X = 1\n", encoding="utf-8")
            (root / "adapters" / "synth_low" / "worker.py").write_text(
                "from .helper import X\nfrom ..synth_high import high_fn\n",
                encoding="utf-8",
            )
            (root / "adapters" / "synth_high" / "__init__.py").write_text(
                "def high_fn() -> int:\n    return 2\n",
                encoding="utf-8",
            )
            graph = analyze_adapter_import_graph(root)
            self.assertIn(("synth_low", "synth_high"), graph["edges"])
            self.assertNotIn(("synth_low", "synth_low"), graph["edges"])

            policy = {
                "adapter_root": "adapters",
                "skip_files": ["adapters/__init__.py"],
                "package_layers": {"synth_low": 1, "synth_high": 5},
                "legacy_allowed_edges": {},
                "max_cycle_components": 0,
                "legacy_allowed_cycle_members": [],
                "plc0415_scan_roots": ["adapters"],
                "max_plc0415_count": 0,
            }
            findings = adapter_layer_dag_check(root, policy=policy)
            self.assertTrue(
                any("synth_low->synth_high" in item for item in findings),
                f"expected relative upward edge finding, got {findings!r}",
            )

    def test_handoff_structural_assertions_and_retired_legacy_350_caps(self) -> None:
        handoff = Path("HANDOFF.md").read_text(encoding="utf-8")
        self.assertNotIn("8e2e424", handoff)
        self.assertNotIn("PR #134", handoff)
        for section in (
            "## Current repository state",
            "## Key design decisions for fresh sessions",
            "## Checks",
            "## Transition note",
        ):
            self.assertIn(section, handoff)

        stale_cap_re = re.compile(r"assertLessEqual\([^\n]*splitlines\(\)[^\n]*,\s*350\b")
        offenders: list[str] = []
        for test_file in sorted(Path("tests").glob("test_*.py")):
            if test_file.name == Path(__file__).name:
                continue
            text = test_file.read_text(encoding="utf-8")
            if stale_cap_re.search(text):
                offenders.append(test_file.as_posix())
        self.assertEqual(offenders, [], f"stale <=350 module-line tests remain: {offenders}")


class Issue255DrainAccountingAndRateLimitLabelTests(unittest.TestCase):
    """Anti-mock verification of Issue #255 skipped-cooling accounting and [RATE_LIMITED] labels."""

    def test_skipped_cooling_runs_excluded_from_trials_recorded_and_budget_ledger(self) -> None:
        job = {
            "pass_index": 1,
            "tested_role": "drafter",
            "slot_id": "synth_cloud_rl",
            "display_slot_id": "synth_cloud_rl",
            "checker_slot_id": "synth_checker",
            "case": {"case_id": "synth_c1"},
        }
        http_429_run = {
            "slot_id": "synth_cloud_rl",
            "status": "blocked",
            "agreement_status": "blocked",
            "rate_limited": True,
            "infra_fault": True,
            "last_http_status": 429,
            "failure_reason": "rate_limit_exceeded",
            "last_error_reason": "HTTP 429 (rate_limit_exceeded; retry_after=30s)",
            "input_tokens": 0,
            "output_tokens": 0,
            "latency_ms": 42,
            "estimated_cost_usd": 0.0,
        }
        cooling_skips = [
            build_skipped_cooling_metric(job, 30.0, "pool:synth_rl", cooldown_scope="pool")
            for _ in range(32)
        ]
        cal_summary = summarize_calibrate_runs([http_429_run, *cooling_skips])
        self.assertEqual(cal_summary["trials_recorded"], 1)

        funnel_summary = summarize_funnel_runs([http_429_run, *cooling_skips], "screen")
        self.assertEqual(funnel_summary["trials_recorded"], 1)

        zero_http_only = summarize_calibrate_runs(
            [
                *cooling_skips[:2],
                build_skipped_cooling_metric(job, 60.0, "slot:x", cooldown_scope="slot_timeout"),
                {
                    "skipped_variant_quarantined": True,
                    "failure_reason": "skipped_variant_quarantined",
                },
                build_checker_unavailable_metric(job),
            ]
        )
        self.assertEqual(zero_http_only["trials_recorded"], 0)

        scope_key = "model:synth_rl_prov:synth-rl-model"
        item = {
            "provider": "synth_rl_prov",
            "upstream_model": "synth-rl-model",
            "session_budget_cap": 10,
            "budget_scope_key": scope_key,
            "window_metric": "requests",
        }
        ledger = SessionBudgetLedger()
        ledger.reserve(item)
        ledger.settle(item, DrainOutcome.FAILED, cal_summary)
        self.assertEqual(ledger.used[scope_key], 1)
        self.assertEqual(ledger.remaining_budget(item), 9)

        wave_state = DrainWaveState()
        wave_state.note(item, DrainOutcome.FAILED, 0.0, cal_summary)
        self.assertEqual(wave_state.by_prov["synth_rl_prov"], 1)
        self.assertEqual(wave_state.by_model["synth_rl_prov:synth-rl-model"], 1)
        self.assertEqual(wave_state.cal_trials, 1)

    def test_rate_limited_finding_uses_rate_limit_metadata_never_unrelated_failure_reason(
        self,
    ) -> None:
        runs = [
            {
                "slot_id": "synth_rl_slot",
                "status": "blocked",
                "agreement_status": "blocked",
                "rate_limited": True,
                "infra_fault": True,
                "last_http_status": 429,
                "failure_reason": "rate_limit_exceeded",
                "last_error_reason": (
                    "HTTP 429 (rate_limit_exceeded; retry_after=25s, quota_source=provider_header)"
                ),
                "latency_ms": 50,
            },
            {
                "slot_id": "synth_rl_slot",
                "status": "blocked",
                "agreement_status": "blocked",
                "verdict_valid": True,
                "benchmark_passed": False,
                "failure_reason": "rubber_stamp_approval",
                "last_error_reason": "rubber_stamp_approval",
                "latency_ms": 90,
            },
        ]
        summary = summarize_sweep_results(runs)
        recs = derive_actionable_recommendations(summary)
        rl_lines = [line for line in recs if line.startswith("[RATE_LIMITED]")]
        self.assertEqual(len(rl_lines), 1)
        self.assertNotIn("(rubber_stamp_approval)", rl_lines[0])
        self.assertIn("429", rl_lines[0])

        direct_recs = derive_actionable_recommendations(
            {
                "by_slot": {
                    "synth_direct_slot": {
                        "runs": 2,
                        "capability_runs": 1,
                        "pass_rate": 0.0,
                        "verdict_compliance_rate": 1.0,
                        "rate_limit_hits": 1,
                        "failure_reason": "rubber_stamp_approval",
                        "last_error_reason": "rubber_stamp_approval",
                    }
                }
            }
        )
        direct_rl = [line for line in direct_recs if line.startswith("[RATE_LIMITED]")]
        self.assertEqual(len(direct_rl), 1)
        self.assertNotIn("(rubber_stamp_approval)", direct_rl[0])
        self.assertIn("(rate_limit_exceeded)", direct_rl[0])


if __name__ == "__main__":
    unittest.main()
