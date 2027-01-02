"""Tests for function_length_ratchet_gate, adapter_layer_dag_gate, Issue #250, and subpackages."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import adapters.drain as drain_pkg
import adapters.eval_parts as eval_parts_pkg
import adapters.eval_parts.benchmarks as eval_benchmarks_pkg
import adapters.eval_parts.canaries as eval_canaries_pkg
import adapters.eval_parts.execution as eval_execution_pkg
import adapters.eval_parts.faults as eval_faults_pkg
import adapters.eval_parts.scheduling as eval_scheduling_pkg
import adapters.eval_parts.scoring as eval_scoring_pkg
import adapters.eval_sweep as eval_sweep_pkg
import adapters.model_check as model_check_pkg
import adapters.model_check_parts as model_check_parts_pkg
from adapters import cli as unified_cli
from adapters.cli import build_unified_cli_parser, run_unified_cli
from adapters.contract_parts import http_headers, lineage, modality_metadata
from adapters.contracts import EnvSecretResolver, SecretResolverRegistry
from adapters.drain import add_drain_parser, handle_drain
from adapters.drain.execution import funnel, modes
from adapters.drain.execution.runner import execute_drain_waves
from adapters.drain.planning.preflight import build_sweep_control_opts
from adapters.drain.reporting import brief
from adapters.drain.reporting import cli as drain_cli
from adapters.eval_parts.benchmarks import trace_regression
from adapters.eval_parts.execution import modality
from adapters.eval_parts.execution.runtime_policy import EvalRuntimePolicy
from adapters.eval_parts.faults import (
    build_checker_unavailable_metric,
    build_skipped_cooling_metric,
    build_timeout_metric,
    check_job_pool_cooldown,
    checker_fault_from_trajectory,
    checker_infra_active,
    find_catalog_slot_entry,
    gates_only_diversity_block,
    infra_faults,
    quarantine,
    report_has_failure,
    verdict_is_valid,
)
from adapters.eval_parts.scheduling import explore_state, variants
from adapters.eval_parts.scoring import checker_scoring, metrics, pareto
from adapters.eval_parts.scoring import digest as eval_digest
from adapters.model_check_parts import prompt_assembly
from adapters.model_check_parts import reports as mc_reports
from adapters.model_check_parts import routing as mc_routing
from adapters.model_check_parts import runner as mc_runner
from adapters.onboarding_parts import local_roster_hygiene, local_vram, provider_cache
from adapters.quota_engine import catalog as qe_catalog
from adapters.quota_engine import compat_bridge, scarcity
from adapters.quota_engine import report as qe_report
from adapters.quota_engine.classifier_rules import TOKENS_PER_NEURON, neurons_to_max_tokens
from adapters.quota_parts import admission_types, compute_cloud_signals
from adapters.runtime_invariants.drain_and_discovery_checks import _chat_or_verdict_http
from adapters.runtime_invariants.fixtures import (
    MINI_BENCHMARKS,
    make_memory_engine,
    make_models_probe_response,
    synth_cloud_slot,
)
from adapters.transport import HttpTransportResponse

from mprovenAI.harness.architecture_checks import (
    adapter_layer_dag_check,
    function_length_ratchet_check,
)
from mprovenAI.harness.architecture_checks.adapter_layer_dag import (
    _load_gate_policy as _load_dag_policy,
)
from mprovenAI.harness.architecture_checks.adapter_layer_dag import (
    analyze_adapter_import_graph,
    count_plc0415_lazy_imports,
)
from mprovenAI.harness.code_check_rules.sprawl_and_doc_budget import (
    count_package_modules,
    package_sprawl_and_doc_budget_check,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _synth_function_body(name: str, total_lines: int) -> str:
    body_lines = max(1, total_lines - 2)
    stmts = "\n".join(f"    x += {i}" for i in range(body_lines))
    return f"def {name}(x: int) -> int:\n{stmts}\n    return x\n"


class FunctionLengthRatchetGateTests(unittest.TestCase):
    """Verify function_length_ratchet_gate live and on synthetic growth/overage cases."""

    def test_live_repository_passes_function_length_ratchet(self) -> None:
        self.assertEqual(function_length_ratchet_check(REPO_ROOT), [])

    def test_fails_on_new_function_over_60_lines_and_baselined_growth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            mod = ws / "src" / "synth_pkg" / "sample.py"
            mod.parent.mkdir(parents=True, exist_ok=True)
            mod.write_text(
                _synth_function_body("synth_long_new", 61),
                encoding="utf-8",
            )
            policy: dict[str, Any] = {
                "scan_roots": ["src", "adapters"],
                "max_function_lines": 60,
                "grandfathered_baseline_count": 0,
                "grandfathered_function_ceilings": {},
            }
            hits = function_length_ratchet_check(ws, policy=policy)
            self.assertTrue(any("synth_long_new" in h and "61 lines" in h for h in hits), hits)

            key = "src/synth_pkg/sample.py::synth_long_new"
            baselined_policy = {
                "scan_roots": ["src", "adapters"],
                "max_function_lines": 60,
                "grandfathered_baseline_count": 1,
                "grandfathered_function_ceilings": {key: 61},
            }
            self.assertEqual(function_length_ratchet_check(ws, policy=baselined_policy), [])

            # Shrinking below ceiling stays green
            mod.write_text(_synth_function_body("synth_long_new", 55), encoding="utf-8")
            self.assertEqual(function_length_ratchet_check(ws, policy=baselined_policy), [])

            # Growing by 1 line above baselined ceiling fails immediately
            mod.write_text(_synth_function_body("synth_long_new", 62), encoding="utf-8")
            grow_hits = function_length_ratchet_check(ws, policy=baselined_policy)
            self.assertTrue(
                any("synth_long_new" in h and "ratchet ceiling 61" in h for h in grow_hits),
                grow_hits,
            )


class AdapterLayerDagGateTests(unittest.TestCase):
    """Verify adapter_layer_dag_gate live and on synthetic layer, cycle, and PLC0415 violations."""

    def test_live_repository_passes_adapter_layer_dag(self) -> None:
        self.assertEqual(adapter_layer_dag_check(REPO_ROOT), [])

    def test_drain_promoted_to_layer6_legacy_dir_retired_and_cli_dry_run_routes_cleanly(
        self,
    ) -> None:
        # 1. Legacy Layer 2 drain directory is retired with zero L2 -> L6 shim back-edges.
        self.assertFalse((REPO_ROOT / "adapters" / "quota_engine" / "drain").exists())
        self.assertFalse(hasattr(compat_bridge, "handle_drain"))
        self.assertFalse(hasattr(compat_bridge, "add_drain_parser"))
        graph = analyze_adapter_import_graph(REPO_ROOT)
        self.assertNotIn(("quota_engine", "drain"), graph["edges"])

        # 2. "drain" sits at Layer 6 with tightened DAG, SCC, and PLC0415 ceilings.
        policy = _load_dag_policy(REPO_ROOT)
        self.assertEqual(policy["package_layers"].get("drain"), 6)
        self.assertLessEqual(len(policy["legacy_allowed_edges"]), 7)
        self.assertLessEqual(len(policy["legacy_allowed_cycle_members"]), 8)
        self.assertLessEqual(policy["max_cycle_components"], 1)
        plc_count, _ = count_plc0415_lazy_imports(REPO_ROOT)
        self.assertLessEqual(plc_count, policy["max_plc0415_count"])
        self.assertEqual(adapter_layer_dag_check(REPO_ROOT), [])

        # 3. Unified CLI drain --dry-run routes cleanly through Layer 6 adapters.drain.
        self.assertIs(add_drain_parser, drain_cli.add_drain_parser)
        self.assertIs(handle_drain, drain_cli.handle_drain)
        self.assertIs(unified_cli._default_handlers()["drain"], drain_cli.handle_drain)
        parser = build_unified_cli_parser()
        args = parser.parse_args(["drain", "--for", "1h", "--dry-run", "--no-prompt", "--json"])
        self.assertEqual(args.verb, "drain")
        self.assertTrue(args.dry_run)
        engine, store = make_memory_engine(datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC))
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = run_unified_cli(
                    ["drain", "--for", "1h", "--dry-run", "--no-prompt", "--json"],
                    handlers={
                        "drain": lambda ns: handle_drain(
                            ns, engine=engine, models_catalog={"models": []}
                        )
                    },
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["status"], "dry_run")
            self.assertFalse(payload["catalogs_mutated"])
        finally:
            store.close()

    def _base_policy(self) -> dict[str, Any]:
        return {
            "adapter_root": "adapters",
            "skip_files": ["adapters/__init__.py"],
            "package_layers": {
                "synth_low": 0,
                "synth_mid_a": 2,
                "synth_mid_b": 2,
                "synth_high": 4,
            },
            "legacy_allowed_edges": {},
            "max_cycle_components": 0,
            "legacy_allowed_cycle_members": [],
            "plc0415_scan_roots": ["src", "adapters"],
            "max_plc0415_count": 0,
        }

    def test_fails_on_upward_layer_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "adapters" / "synth_low").mkdir(parents=True, exist_ok=True)
            (ws / "adapters" / "synth_high").mkdir(parents=True, exist_ok=True)
            (ws / "adapters" / "synth_high" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
            (ws / "adapters" / "synth_low" / "bad.py").write_text(
                "from adapters.synth_high.mod import VALUE\n", encoding="utf-8"
            )
            hits = adapter_layer_dag_check(ws, policy=self._base_policy())
            self.assertTrue(any("synth_low->synth_high" in h for h in hits), hits)

    def test_fails_on_two_package_same_layer_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "adapters" / "synth_mid_a").mkdir(parents=True, exist_ok=True)
            (ws / "adapters" / "synth_mid_b").mkdir(parents=True, exist_ok=True)
            (ws / "adapters" / "synth_mid_a" / "a.py").write_text(
                "from adapters.synth_mid_b import b\n", encoding="utf-8"
            )
            (ws / "adapters" / "synth_mid_b" / "b.py").write_text(
                "from adapters.synth_mid_a import a\n", encoding="utf-8"
            )
            hits = adapter_layer_dag_check(ws, policy=self._base_policy())
            self.assertTrue(
                any("strongly connected component" in h or "import cycle" in h for h in hits),
                hits,
            )

    def test_fails_on_plc0415_lazy_import_above_ratchet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "adapters" / "synth_high").mkdir(parents=True, exist_ok=True)
            (ws / "adapters" / "synth_low").mkdir(parents=True, exist_ok=True)
            (ws / "adapters" / "synth_low" / "leaf.py").write_text("X = 1\n", encoding="utf-8")
            (ws / "adapters" / "synth_high" / "lazy.py").write_text(
                "def f() -> int:\n"
                "    from adapters.synth_low.leaf import X  # noqa: PLC0415\n"
                "    return X\n",
                encoding="utf-8",
            )
            hits = adapter_layer_dag_check(ws, policy=self._base_policy())
            self.assertTrue(any("PLC0415" in h for h in hits), hits)


class Issue250IntraSweepBudgetUnitAlignmentTests(unittest.TestCase):
    """Anti-mock verification of Issue #250 intra-sweep token, neuron, and request caps."""

    def test_build_sweep_control_opts_maps_all_window_metrics(self) -> None:
        self.assertIs(modes._sweep_control_opts, build_sweep_control_opts)
        self.assertIs(funnel.build_sweep_control_opts, build_sweep_control_opts)
        self.assertEqual(
            build_sweep_control_opts({"remaining_session_budget": 4}),
            {"budget_config": {"max_iterations": 4}},
        )
        self.assertEqual(
            build_sweep_control_opts({"remaining_session_budget": 4, "window_metric": "requests"}),
            {"budget_config": {"max_iterations": 4}},
        )
        self.assertEqual(
            build_sweep_control_opts({"remaining_session_budget": 1500, "window_metric": "tokens"}),
            {"budget_config": {"max_total_tokens": 1500}},
        )
        self.assertEqual(
            build_sweep_control_opts({"remaining_session_budget": 200, "window_metric": "neurons"}),
            {"budget_config": {"max_total_tokens": neurons_to_max_tokens(200)}},
        )
        self.assertEqual(neurons_to_max_tokens(200), 200 * TOKENS_PER_NEURON)

    def _run_calibrate_drain(
        self,
        *,
        window_metric: str,
        session_cap: int,
        prompt_tokens: int = 600,
        comp_tokens: int = 400,
    ) -> tuple[dict[str, Any], list[str]]:
        now = datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC)
        ends = now + timedelta(hours=2)
        drafter = synth_cloud_slot(
            "synth_cap_dr",
            provider="synth_cap_prov",
            endpoint_url="https://synth-cap.invalid/v1",
            upstream_model="synth-cap-chat",
        )
        checker = synth_cloud_slot(
            "synth_cap_chk",
            provider="synth_router",
            endpoint_url="https://synth-router.invalid/v1",
            upstream_model="synth-omega-12b",
        )
        models = {"models": [drafter, checker]}
        fast_secrets = {
            "adapters": [
                {
                    "id": "local_env",
                    "preference_rank": 1,
                    "status": "active",
                    "allowed_environments": ["local"],
                }
            ]
        }
        fast_reg = SecretResolverRegistry([EnvSecretResolver(env_getter=lambda _k: None)])
        seen: list[str] = []

        def probe_fn(_u: str, _h: Mapping[str, str], _t: int) -> HttpTransportResponse:
            return make_models_probe_response(("synth-cap-chat", "synth-omega-12b"))

        item = {
            "slot_id": "synth_cap_dr",
            "provider": "synth_cap_prov",
            "upstream_model": "synth-cap-chat",
            "checker_slot_id": "synth_cap_chk",
            "limit_scope": "account_wide",
            "lane_key": "synth_cap_prov",
            "remaining_requests": 10000,
            "limit_requests": 10000,
            "pacing_layer": "reset_proportional",
            "session_budget_cap": session_cap,
            "budget_scope_key": f"account:synth_cap_prov:{window_metric}",
            "window_metric": window_metric,
            "window_name": f"daily_{window_metric}",
            "window_scope": "account",
        }
        plan: dict[str, Any] = {
            "mode": "calibrate",
            "started_at_utc": now.isoformat().replace("+00:00", "Z"),
            "ends_at_utc": ends.isoformat().replace("+00:00", "Z"),
            "effective_stop_utc": ends.isoformat().replace("+00:00", "Z"),
            "wake_buffer_minutes": 0,
            "use_post_reset_budget": False,
            "max_cost_usd": 0.0,
            "max_consecutive_infra_errors_per_model": 2,
            "expiring_first_wave": [],
            "standard_cloud_wave": [item],
            "local_lanes": [],
        }
        engine, store = make_memory_engine(now)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                runner = modes.build_default_drain_job_runner(
                    mode="calibrate",
                    models_catalog=models,
                    trajectory_log_path=Path(tmp) / f"{window_metric}.jsonl",
                    benchmarks_catalog=MINI_BENCHMARKS,
                    http_transport=_chat_or_verdict_http(
                        seen, prompt_tokens=prompt_tokens, comp_tokens=comp_tokens
                    ),
                    probe_transport=probe_fn,
                    secrets_catalog=fast_secrets,
                    secret_resolver=fast_reg,
                    env_getter=lambda _k: None,
                )
                metrics_out = execute_drain_waves(
                    engine,
                    plan,
                    {"session_id": f"drain_synth_{window_metric}", "status": "running"},
                    job_runner=runner,
                    clock=lambda: now,
                    sleeper=lambda _s: None,
                    max_iterations=5,
                    max_parallel_lanes=1,
                    warehouse_projector=lambda: {"rows_ingested": 1},
                )
        finally:
            store.close()
        return metrics_out, seen

    def test_calibrate_drain_enforces_neuron_token_and_request_caps(self) -> None:
        neuron_metrics, neuron_seen = self._run_calibrate_drain(
            window_metric="neurons", session_cap=200
        )
        neuron_calls = neuron_seen.count("synth-cap-chat")
        self.assertGreaterEqual(neuron_calls, 1)
        self.assertLessEqual((neuron_calls * 1000) // TOKENS_PER_NEURON, 200)
        self.assertLessEqual(int(neuron_metrics["jobs_completed"]), 2)

        token_metrics, token_seen = self._run_calibrate_drain(
            window_metric="tokens", session_cap=2000
        )
        token_calls = token_seen.count("synth-cap-chat")
        self.assertGreaterEqual(token_calls, 1)
        self.assertLessEqual(token_calls * 1000, 2000)
        self.assertLessEqual(int(token_metrics["jobs_completed"]), 2)

        req_metrics, req_seen = self._run_calibrate_drain(window_metric="requests", session_cap=2)
        self.assertEqual(req_seen.count("synth-cap-chat"), 2)
        self.assertEqual(int(req_metrics["jobs_completed"]), 1)


class NestedBoundedSubpackageAndCohesionTests(unittest.TestCase):
    """Verify nested subpackages pass sprawl gate and untangled helper exports stay intact."""

    def test_nested_bounded_subpackages_do_not_penalize_parent_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            parent = ws / "adapters" / "synth_parent"
            child_a = parent / "sub_a"
            child_b = parent / "sub_b"
            child_a.mkdir(parents=True, exist_ok=True)
            child_b.mkdir(parents=True, exist_ok=True)
            for idx in range(15):
                (parent / f"m_{idx}.py").write_text("X = 1\n", encoding="utf-8")
            for idx in range(10):
                (child_a / f"a_{idx}.py").write_text("X = 1\n", encoding="utf-8")
                (child_b / f"b_{idx}.py").write_text("X = 1\n", encoding="utf-8")
            doc_p = ws / "docs" / "architecture.md"
            doc_p.parent.mkdir(parents=True, exist_ok=True)
            doc_p.write_text("# Synth\n\nShort paragraph.\n", encoding="utf-8")
            counts = count_package_modules(ws, ("adapters",))
            self.assertEqual(counts["adapters/synth_parent"], 15)
            self.assertEqual(counts["adapters/synth_parent/sub_a"], 10)
            self.assertEqual(counts["adapters/synth_parent/sub_b"], 10)
            policy = {
                "package_roots": ["adapters"],
                "max_modules_per_package": 15,
                "grandfathered_package_module_caps": {},
                "doc_budget_targets": ["docs/architecture.md"],
                "max_doc_paragraph_chars": 1800,
            }
            self.assertEqual(package_sprawl_and_doc_budget_check(ws, policy=policy), [])
            # Adding a 16th flat module in the parent fails
            (parent / "m_15.py").write_text("X = 1\n", encoding="utf-8")
            hits = package_sprawl_and_doc_budget_check(ws, policy=policy)
            self.assertTrue(any("adapters/synth_parent" in h and "16" in h for h in hits), hits)

    def test_six_untangled_helper_groups_live_in_cohesive_owners(self) -> None:
        # 1. Scarcity signal moved out of drain/brief.py -> quota_engine/scarcity.py
        self.assertIs(compat_bridge.compute_scarcity_signal, scarcity.compute_scarcity_signal)
        self.assertFalse(hasattr(brief, "compute_scarcity_signal"))
        # 2. Quota cell parser moved back to quota_engine/catalog.py
        self.assertIs(compat_bridge.parse_quota_cell, qe_catalog.parse_quota_cell)
        self.assertEqual(qe_catalog.parse_quota_cell("7 / 14.4K"), (7, 14400))
        # 3. Model-check dependencies & system text stay outside reports.py (merged summary_card)
        self.assertTrue(callable(mc_runner.resolve_check_dependencies))
        self.assertTrue(callable(prompt_assembly.resolve_role_system_text))
        self.assertFalse(hasattr(mc_reports, "resolve_check_dependencies"))
        self.assertFalse(hasattr(mc_reports, "resolve_role_system_text"))
        # 4. Feedback/metric helpers stay outside scoring/pareto.py (merged pareto_bias)
        self.assertIsInstance(eval_digest.EMPTY_SUMMARY_BUCKET, dict)
        self.assertTrue(callable(quarantine.build_slot_feedback_rows))
        self.assertTrue(callable(metrics.passing_latency_ms))
        self.assertTrue(callable(metrics.checker_fault_metric_fields))
        self.assertFalse(hasattr(pareto, "EMPTY_SUMMARY_BUCKET"))
        self.assertFalse(hasattr(pareto, "build_slot_feedback_rows"))
        # 5. Infra metric builders stay outside scheduling/explore_state.py (merged cooling)
        self.assertIs(infra_faults.find_catalog_slot_entry, find_catalog_slot_entry)
        self.assertIs(
            infra_faults.build_checker_unavailable_metric, build_checker_unavailable_metric
        )
        self.assertIs(infra_faults.build_timeout_metric, build_timeout_metric)
        self.assertIs(infra_faults.build_skipped_cooling_metric, build_skipped_cooling_metric)
        self.assertIs(infra_faults.check_job_pool_cooldown, check_job_pool_cooldown)
        self.assertFalse(hasattr(explore_state, "check_job_pool_cooldown"))
        # 6. Checker-fault & variant helpers stay outside trace_regression.py
        self.assertIn("checker_unavailable", infra_faults.CHECKER_INFRA_IDS)
        self.assertIs(metrics.variant_step_name, variants.variant_step_name)
        self.assertTrue(callable(variants.isolate_variant_slot))
        self.assertTrue(callable(verdict_is_valid))
        self.assertTrue(callable(checker_infra_active))
        self.assertTrue(callable(report_has_failure))
        self.assertTrue(callable(gates_only_diversity_block))
        self.assertTrue(callable(checker_fault_from_trajectory))
        self.assertFalse(hasattr(trace_regression, "CHECKER_INFRA_IDS"))
        self.assertFalse(hasattr(trace_regression, "verdict_is_valid"))

    def test_public_all_exports_resolve_on_refactored_modules(self) -> None:
        modules = (
            qe_report,
            compat_bridge,
            drain_pkg,
            http_headers,
            lineage,
            modality_metadata,
            eval_sweep_pkg,
            eval_parts_pkg,
            eval_benchmarks_pkg,
            eval_canaries_pkg,
            eval_scheduling_pkg,
            eval_execution_pkg,
            eval_faults_pkg,
            eval_scoring_pkg,
            model_check_pkg,
            model_check_parts_pkg,
        )
        self.assertNotIn("write_morning_brief_file", qe_report.__all__)
        for mod in modules:
            exported = getattr(mod, "__all__", ())
            self.assertTrue(exported, f"{mod.__name__} defines empty __all__")
            for sym in exported:
                self.assertTrue(
                    hasattr(mod, sym), f"{mod.__name__}.__all__ lists missing symbol {sym!r}"
                )

    def test_pr_c3_package_consolidation_sprawl_and_dag_ratchets(self) -> None:
        counts = count_package_modules(REPO_ROOT, ("adapters",))
        # 1. adapters/eval_parts/ top-level <= 3 and every nested subpackage <= 12 modules.
        self.assertLessEqual(counts.get("adapters/eval_parts", 0), 3)
        subpackages = {
            key: count for key, count in counts.items() if key.startswith("adapters/eval_parts/")
        }
        self.assertEqual(
            set(subpackages),
            {
                "adapters/eval_parts/benchmarks",
                "adapters/eval_parts/canaries",
                "adapters/eval_parts/execution",
                "adapters/eval_parts/faults",
                "adapters/eval_parts/scheduling",
                "adapters/eval_parts/scoring",
            },
        )
        for pkg_key, mod_count in subpackages.items():
            self.assertLessEqual(mod_count, 12, f"{pkg_key} exceeded 12 modules: {mod_count}")

        # 2. adapters/model_check_parts/ non-init module count <= 20.
        self.assertLessEqual(counts.get("adapters/model_check_parts", 0), 20)

        # 3. Zero ("model_check_parts", "eval_parts") upward edge in adapter import graph.
        graph = analyze_adapter_import_graph(REPO_ROOT)
        self.assertNotIn(("model_check_parts", "eval_parts"), graph["edges"])
        dag_policy = _load_dag_policy(REPO_ROOT)
        self.assertNotIn("model_check_parts->eval_parts", dag_policy["legacy_allowed_edges"])
        self.assertLessEqual(len(dag_policy["legacy_allowed_edges"]), 6)
        self.assertLess(dag_policy["max_plc0415_count"], 61)

        # 4. Retired modality_metadata.py and model_lineage.py shims are absent from disk.
        self.assertFalse((REPO_ROOT / "adapters" / "eval_parts" / "modality_metadata.py").exists())
        self.assertFalse(
            (REPO_ROOT / "adapters" / "model_check_parts" / "model_lineage.py").exists()
        )

        # 5. package_sprawl_and_doc_budget_check passes with cap=25 and only 2 grandfathered dirs.
        self.assertEqual(package_sprawl_and_doc_budget_check(REPO_ROOT), [])
        hygiene_shard = json.loads(
            (REPO_ROOT / "catalogs" / "gates" / "03_catalog_and_roadmap_hygiene.json").read_text(
                encoding="utf-8"
            )
        )
        sprawl_gate = next(
            g
            for g in hygiene_shard["gates"]
            if g.get("check_id") == "package_sprawl_and_doc_budget_gate"
        )
        sprawl_policy = sprawl_gate["sprawl_and_doc_budget_policy"]
        self.assertEqual(sprawl_policy["max_modules_per_package"], 25)
        self.assertEqual(
            set(sprawl_policy["grandfathered_package_module_caps"]),
            {"adapters/onboarding_parts", "adapters/quota_parts"},
        )

    def test_downward_single_source_reexports_eliminate_cross_layer_duplicates(self) -> None:
        self.assertIs(
            modality.FALLBACK_NON_CHAT_PATTERNS,
            modality_metadata.FALLBACK_NON_CHAT_PATTERNS,
        )
        self.assertIs(
            modality.FALLBACK_NON_CHAT_MODALITY_PATTERNS,
            modality_metadata.FALLBACK_NON_CHAT_MODALITY_PATTERNS,
        )
        self.assertIs(
            checker_scoring.estimate_vram_eviction_penalty_ms,
            mc_routing.estimate_vram_eviction_penalty_ms,
        )
        self.assertIs(
            provider_cache.DEFAULT_PROVIDER_MODELS_CACHE_PATH,
            compute_cloud_signals.DEFAULT_PROVIDER_MODELS_CACHE_PATH,
        )
        self.assertEqual(
            provider_cache.DEFAULT_PROVIDER_CACHE_TTL_SECONDS,
            compute_cloud_signals.DEFAULT_PROVIDER_CACHE_TTL_SECONDS,
        )
        self.assertIs(
            provider_cache.load_provider_models_cache,
            compute_cloud_signals.load_provider_models_cache,
        )
        self.assertIs(local_vram.build_ollama_ps_url, admission_types.build_ollama_ps_url)
        self.assertIs(local_vram.parse_ollama_ps_entries, admission_types.parse_ollama_ps_entries)
        self.assertIs(
            local_vram.probe_loaded_local_models, admission_types.probe_loaded_local_models
        )
        self.assertIs(local_vram.shares_local_loopback_host, lineage.shares_local_loopback_host)
        self.assertIs(local_vram.is_co_resident_in_vram, lineage.is_co_resident_in_vram)
        self.assertIs(local_vram.loaded_models_from_runtimes, lineage.loaded_models_from_runtimes)
        self.assertTrue(
            local_vram.shares_local_loopback_host(
                "http://127.0.0.1:11434/v1", "http://localhost:11434/v1"
            )
        )
        self.assertTrue(
            local_vram.shares_local_loopback_host(
                "http://[::1]:11434/v1", "http://localhost:11434/v1"
            )
        )
        self.assertEqual(
            lineage.canonical_local_endpoint("http://0.0.0.0:11434/v1/"),
            "http://localhost:11434/v1",
        )
        self.assertEqual(
            local_roster_hygiene.DEFAULT_HYGIENE_POLICY_PATH,
            lineage.DEFAULT_LINEAGE_POLICY_PATH,
        )
        # Unittest guard blocks live HTTP when probe_transport is None, while accepting fakes.
        self.assertIsNone(admission_types.probe_vram_tags("http://localhost:11434/v1"))
        seen_urls: list[str] = []

        def fake_ps(url: str, _headers: Mapping[str, str], _timeout: int) -> HttpTransportResponse:
            seen_urls.append(url)
            return HttpTransportResponse(
                status_code=200,
                body=json.dumps({"models": [{"name": "synth-local:8b", "size_vram": 4096}]}),
                headers={},
                latency_ms=1,
            )

        self.assertEqual(
            admission_types.probe_vram_tags("http://0.0.0.0:11434/v1", probe_transport=fake_ps),
            {"synth-local:8b"},
        )
        self.assertEqual(seen_urls, ["http://127.0.0.1:11434/api/ps"])

    def test_http_headers_resolve_resilience_catalog_from_repo_root_outside_cwd(self) -> None:
        prev_cwd = Path.cwd()
        http_headers.clear_rate_limit_header_pattern_cache()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                os.chdir(tmp)
                try:
                    self.assertFalse(Path("catalogs/resilience.json").exists())
                    patterns = http_headers.active_rate_limit_header_patterns()
                    self.assertIn("x-ratelimit-limit-*", patterns)
                    self.assertIn("x-ratelimit-remaining-*", patterns)
                    self.assertIn("x-ratelimit-reset-*", patterns)
                    self.assertIn("retry-after", patterns)
                    captured = http_headers.capture_live_rate_limit_headers(
                        {
                            "X-RateLimit-Remaining-Requests": "42",
                            "X-RateLimit-Custom-Noise": "ignore-me",
                            "Retry-After": "12",
                            "Authorization": "Bearer secret-token",
                        }
                    )
                    self.assertEqual(
                        captured,
                        {
                            "X-RateLimit-Remaining-Requests": "42",
                            "Retry-After": "12",
                        },
                    )
                finally:
                    os.chdir(prev_cwd)
        finally:
            os.chdir(prev_cwd)
            http_headers.clear_rate_limit_header_pattern_cache()

    def test_sharded_catalog_resolution_and_cold_load_fallback_never_returns_zero(self) -> None:
        prev_cwd = Path.cwd()
        expected_repo_swap = float(EvalRuntimePolicy().local_cold_load_swap_fallback_ms)
        self.assertGreater(expected_repo_swap, 0.0)
        try:
            # 1. Temp CWD with relative sharded catalogs/eval_benchmarks/*.json resolves locally.
            with tempfile.TemporaryDirectory() as tmp_sharded:
                shard_dir = Path(tmp_sharded) / "catalogs" / "eval_benchmarks"
                shard_dir.mkdir(parents=True, exist_ok=True)
                shard_file = shard_dir / "01_core_benchmarks.json"
                shard_file.write_text(
                    json.dumps(
                        {
                            "local_roster_hygiene_policy": {
                                "min_samples_for_advisory": 5,
                                "weak_pass_rate_ceiling": 0.55,
                                "high_pass_keep_floor": 0.91,
                                "slow_warm_p50_ms_ceiling": 9500,
                                "keep_top_n_fast_reliable": 3,
                            },
                            "eval_runtime_policy": {
                                "local_cold_load_swap_fallback_ms": 12345,
                            },
                            "cases": [],
                        }
                    ),
                    encoding="utf-8",
                )
                os.chdir(tmp_sharded)
                try:
                    floors = lineage.load_roster_hygiene_floors()
                    self.assertEqual(floors["high_pass_keep_floor"], 0.91)
                    self.assertEqual(mc_routing._local_cold_load_swap_fallback_ms(), 12345.0)
                    policy = local_roster_hygiene.load_local_roster_hygiene_policy()
                    self.assertEqual(policy.high_pass_keep_floor, 0.91)
                    self.assertEqual(policy.min_samples_for_advisory, 5)
                    # Updating the shard invalidates the mtime/size cache cleanly.
                    shard_file.write_text(
                        json.dumps(
                            {
                                "local_roster_hygiene_policy": {
                                    "min_samples_for_advisory": 6,
                                    "weak_pass_rate_ceiling": 0.6,
                                    "high_pass_keep_floor": 0.925,
                                    "slow_warm_p50_ms_ceiling": 10000,
                                    "keep_top_n_fast_reliable": 2,
                                },
                                "eval_runtime_policy": {
                                    "local_cold_load_swap_fallback_ms": 156789,
                                },
                                "cases": [],
                            }
                        ),
                        encoding="utf-8",
                    )
                    self.assertEqual(
                        lineage.load_roster_hygiene_floors()["high_pass_keep_floor"], 0.925
                    )
                    self.assertEqual(mc_routing._local_cold_load_swap_fallback_ms(), 156789.0)
                finally:
                    os.chdir(prev_cwd)

            # 2. Out-of-repo CWD falls back to repo-root catalogs; missing path never returns 0.0.
            with tempfile.TemporaryDirectory() as tmp_empty:
                os.chdir(tmp_empty)
                try:
                    self.assertFalse(Path("catalogs/eval_benchmarks").exists())
                    repo_floors = lineage.load_roster_hygiene_floors()
                    self.assertGreater(float(repo_floors["high_pass_keep_floor"]), 0.0)
                    self.assertEqual(
                        mc_routing._local_cold_load_swap_fallback_ms(), expected_repo_swap
                    )
                    missing_path = Path(tmp_empty) / "missing_benchmarks.json"
                    with self.assertRaises(ValueError):
                        lineage.load_roster_hygiene_floors(missing_path)
                    missing_swap = mc_routing._local_cold_load_swap_fallback_ms(missing_path)
                    self.assertGreater(missing_swap, 0.0)
                    self.assertEqual(missing_swap, expected_repo_swap)
                finally:
                    os.chdir(prev_cwd)
        finally:
            os.chdir(prev_cwd)

    def test_gate_catalog_concrete_python_target_scopes_exist_on_disk(self) -> None:
        gate_shards = sorted((REPO_ROOT / "catalogs" / "gates").glob("*.json"))
        self.assertTrue(gate_shards)
        missing: list[str] = []
        for shard in gate_shards:
            payload = json.loads(shard.read_text(encoding="utf-8"))
            for gate in payload.get("gates", ()):
                check_id = str(gate.get("check_id") or "")
                for scope in gate.get("target_scope", ()):
                    if not isinstance(scope, str) or not scope.endswith(".py"):
                        continue
                    if any(ch in scope for ch in "*?["):
                        continue
                    if not (REPO_ROOT / scope).is_file():
                        missing.append(f"{shard.name}::{check_id} -> {scope}")
        self.assertEqual(missing, [], f"Stale concrete .py target_scope entries: {missing}")


if __name__ == "__main__":
    unittest.main()
