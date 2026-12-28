"""Synthetic regression tests for distinct model-family gate, test speed, discovery, and CLI."""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters.cli import build_unified_cli_parser, check_argv, doctor_argv
from adapters.contracts import EnvSecretResolver
from adapters.eval_parts.explore_state import load_explore_state, save_explore_state
from adapters.eval_parts.runtime_exclusions import record_runtime_exclusion
from adapters.model_check_parts.doctor_summary import format_doctor_summary
from adapters.model_check_parts.feedback_routing import select_slots_with_feedback
from adapters.model_check_parts.gate_loop import run_drafter_checker_gate_loop
from adapters.model_check_parts.model_lineage import (
    canonical_model_family,
    is_same_model_family,
    is_same_model_lineage,
    normalize_model_lineage,
)
from adapters.model_check_parts.reports import format_model_check_summary
from adapters.model_check_parts.reviewer_routing import select_cross_provider_reviewers
from adapters.onboarding_parts.model_onboard_pr import _default_gates_runner
from adapters.onboarding_parts.model_onboard_warehouse import onboard_models_from_warehouse
from adapters.onboarding_parts.model_watchlist import (
    load_model_watchlist,
    record_watchlist_outage,
    save_model_watchlist,
)
from adapters.onboarding_parts.provider_cache import format_provider_discovery_line
from adapters.onboarding_parts.provider_discovery import discover_cloud_provider_models
from adapters.pipeline_parts.routing import select_pipeline_route
from adapters.quota_parts.admission import TelemetryAdmissionController
from adapters.transport import HttpTransportResponse
from scripts import quiet_checks, quiet_checks_parallel, quiet_checks_timings

from mprovenAI.harness.code_checks import distinct_model_family_check
from mprovenAI.harness.gates import negative_framing_detector
from mprovenAI.harness.reflect_readme import apply_reflection, render_coverage_badge


def _slot(slot_id: str, **extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "model_id": slot_id,
        "provider": "synth_prov_a",
        "adapter_type": "openai_compatible",
        "endpoint_url": "https://prov-a.invalid/v1",
        "upstream_model": "synth-org/synth-alpha-70b",
        "api_path": "/chat/completions",
        "health_paths": ["/models"],
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "secret_ref": "secret://local_env/workspace/synth_key",
        "fallback_chain": [],
        "context_window": 32768,
        "max_output_tokens": 2048,
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "latency_p95_ms": 900,
        "tier": "balanced",
        "privacy_tier": "cloud_zero_retention",
        "rpm_limit": 30,
        "tpm_limit": 100000,
        "temperature": 0.0,
        "top_p": 1.0,
        "stop_sequences": [],
        "timeout_seconds": 30,
        "status": "active",
    }
    base.update(extra)
    return base


def _ok_chat(text: str) -> HttpTransportResponse:
    return HttpTransportResponse(
        status_code=200,
        body=json.dumps(
            {
                "choices": [{"message": {"content": text}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10},
            }
        ),
        headers={},
        latency_ms=15,
    )


def _seed_warehouse(db_path: Path, rows: Sequence[tuple[Any, ...]]) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE dim_models (
                model_sk INTEGER PRIMARY KEY, slot_id TEXT, provider TEXT, upstream_model TEXT
            );
            CREATE TABLE fact_trials (
                trial_sk INTEGER PRIMARY KEY, model_sk INTEGER, observed_at_utc TEXT,
                is_capability_trial INTEGER DEFAULT 1, excluded_from_capability INTEGER DEFAULT 0
            );
            CREATE TABLE v_model_behavior_dossier (
                slot_id TEXT, provider TEXT, upstream_model TEXT,
                canonical_lineage TEXT, trial_count INTEGER, pass_rate REAL
            );
            """
        )
        for idx, (sid, prov, up, lin, trials, prate, obs) in enumerate(rows, start=1):
            conn.execute("INSERT INTO dim_models VALUES (?, ?, ?, ?)", (idx, sid, prov, up))
            conn.execute("INSERT INTO fact_trials VALUES (?, ?, ?, 1, 0)", (idx, idx, obs))
            conn.execute(
                "INSERT INTO v_model_behavior_dossier VALUES (?, ?, ?, ?, ?, ?)",
                (sid, prov, up, lin, trials, prate),
            )
        conn.commit()
    finally:
        conn.close()


class TestWorkstream1DistinctModelFamilyGate(unittest.TestCase):
    """Verify canonical_model_family, blocking distinct_model_family_gate, and opt-in flag."""

    def test_family_collapses_sizes_versions_and_tiers_while_lineage_stays_distinct(self) -> None:
        self.assertEqual(canonical_model_family("synth-org/synth-family-120b"), "synth-family")
        self.assertEqual(canonical_model_family("synth-family:20b"), "synth-family")
        self.assertTrue(is_same_model_family("synth-org/synth-family-120b", "synth-family:20b"))
        self.assertFalse(is_same_model_lineage("synth-org/synth-family-120b", "synth-family:20b"))
        self.assertNotEqual(
            normalize_model_lineage("synth-org/synth-family-120b"),
            normalize_model_lineage("synth-family:20b"),
        )

        self.assertEqual(canonical_model_family("synth-3-flash-preview"), "synth")
        self.assertEqual(canonical_model_family("synth-3.1-flash-lite-preview"), "synth")
        self.assertTrue(is_same_model_family("synth-flash-preview", "synth-flash-lite-preview"))
        self.assertFalse(is_same_model_family("synth-alpha-70b", "synth-beta-20b"))

        self.assertTrue(
            distinct_model_family_check(
                {
                    "drafter_provider": "prov_a",
                    "drafter_model": "synth-org/synth-family-120b",
                    "checker_provider": "local_gpu",
                    "checker_model": "synth-family:20b",
                }
            )
        )
        self.assertEqual(
            distinct_model_family_check(
                {
                    "drafter_provider": "prov_a",
                    "drafter_model": "synth-org/synth-family-120b",
                    "checker_provider": "local_gpu",
                    "checker_model": "synth-family:20b",
                    "allow_same_family": True,
                }
            ),
            [],
        )

    def test_gate_loop_blocks_same_family_before_checker_and_routes_to_distinct_family(
        self,
    ) -> None:
        slot_cloud_big = _slot(
            "synth_cloud_big",
            provider="synth_prov_a",
            endpoint_url="https://prov-a.invalid/v1",
            upstream_model="synth-org/synth-family-120b",
        )
        slot_local_small = _slot(
            "synth_local_small",
            provider="local_gpu",
            adapter_type="ollama",
            endpoint_url="http://localhost:11434/v1",
            upstream_model="synth-family:20b",
            secret_ref=None,
            privacy_tier="local_only",
        )
        slot_other_family = _slot(
            "synth_cloud_other",
            provider="synth_prov_b",
            endpoint_url="https://prov-b.invalid/v1",
            upstream_model="synth-org/synth-beta-32b",
        )
        resolver = EnvSecretResolver(env_getter=lambda _k: "synth-secret")

        # 1. Only same-family pair across distinct hosts -> fails closed BEFORE invoking checker!
        called_urls: list[str] = []

        def _transport(url: str, _h: Any, _b: bytes, _t: int) -> HttpTransportResponse:
            called_urls.append(url)
            return _ok_chat("Affirmative draft summary.")

        blocked = run_drafter_checker_gate_loop(
            "Summarize cleanly.",
            drafter_slot_id="synth_cloud_big",
            checker_slot_id="synth_local_small",
            models_catalog={"models": [slot_cloud_big, slot_local_small]},
            secrets_catalog={"adapters": [{"id": "local_env", "status": "active"}]},
            secret_resolver=resolver,
            http_transport=_transport,
        )
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["agreement_status"], "blocked")
        self.assertIsNone(blocked["mismatch_checker"])
        self.assertEqual(len(called_urls), 1)
        self.assertTrue(
            any(h["gate_id"] == "distinct_model_family_gate" for h in blocked["gates"]["hits"])
        )

        # 2. Explicit allow_same_family=True permits the pair cleanly.
        called_urls.clear()
        opted_in = run_drafter_checker_gate_loop(
            "Summarize cleanly.",
            drafter_slot_id="synth_cloud_big",
            checker_slot_id="synth_local_small",
            allow_same_family=True,
            models_catalog={"models": [slot_cloud_big, slot_local_small]},
            secrets_catalog={"adapters": [{"id": "local_env", "status": "active"}]},
            secret_resolver=resolver,
            http_transport=_transport,
        )
        self.assertEqual(opted_in["status"], "ok")
        self.assertEqual(len(called_urls), 2)

        # 3. With a third distinct-family slot available, unpinned routing picks synth_cloud_other.
        three_models = {"models": [slot_cloud_big, slot_local_small, slot_other_family]}
        fb = {
            "slot_outcomes": {
                "synth_cloud_big": {
                    "sample_count": 5,
                    "pass_rate": 0.98,
                    "health_status": "healthy",
                },
                "synth_local_small": {
                    "sample_count": 5,
                    "pass_rate": 0.96,
                    "health_status": "healthy",
                },
                "synth_cloud_other": {
                    "sample_count": 5,
                    "pass_rate": 0.9,
                    "health_status": "healthy",
                },
            }
        }
        picked = select_slots_with_feedback(
            models_catalog=three_models,
            usage_snapshot=None,
            feedback=fb,
            drafter_slot_id="synth_cloud_big",
        )
        assert picked is not None
        self.assertEqual(picked[1], "synth_cloud_other")

        reviewers = select_cross_provider_reviewers(
            drafter_slot_id="synth_cloud_big",
            models_catalog=three_models,
            feedback=fb,
            count=2,
        )
        self.assertEqual([r["slot_id"] for r in reviewers], ["synth_cloud_other"])

        route = select_pipeline_route(
            models_catalog=three_models,
            ready_slot_ids=["synth_cloud_big", "synth_local_small", "synth_cloud_other"],
            admission=TelemetryAdmissionController(),
            feedback=fb,
        )
        self.assertEqual(route["drafter_slot_id"], "synth_cloud_big")
        self.assertEqual([r["slot_id"] for r in route["reviewers"]], ["synth_cloud_other"])

        cli_args = build_unified_cli_parser().parse_args(["check", "Hi", "--allow-same-family"])
        self.assertIn("--allow-same-family", check_argv(cli_args))


class TestWorkstream2GraduationRollbackAndParallelSpeed(unittest.TestCase):
    """Verify rollback with pre-existing 05 shard, LPT sharding, failing-only output, & profile."""

    def test_warehouse_rollback_restores_preexisting_graduated_shard_and_allows_same_family(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            shutil.copytree(Path("catalogs"), ws / "catalogs")
            grad_shard = ws / "catalogs" / "models" / "05_graduated_cloud_slots.json"
            preexisting = json.dumps({"models": []}, indent=2) + "\n"
            grad_shard.write_text(preexisting, encoding="utf-8")
            db_path = ws / "eval_warehouse.sqlite"
            _seed_warehouse(
                db_path,
                [
                    (
                        "cloud_groq_fast",
                        "groq",
                        "synth-org/synth-samefam-120b",
                        "synth-samefam-120b",
                        6,
                        0.95,
                        "2026-12-21T00:00:00Z",
                    ),
                    (
                        "cloud_groq_fast",
                        "groq",
                        "synth-org/synth-samefam-20b",
                        "synth-samefam-20b",
                        6,
                        0.93,
                        "2026-12-21T00:00:00Z",
                    ),
                ],
            )
            rolled = onboard_models_from_warehouse(
                workspace_root=ws,
                analytics_db_path=db_path,
                min_samples=3,
                min_pass_rate=0.85,
                apply=True,
                open_pr=True,
                gates_runner=lambda _root: ["synth_gate: fail"],
            )
            self.assertEqual(rolled["status"], "blocked")
            self.assertTrue(rolled["rolled_back"])
            self.assertEqual(grad_shard.read_text(encoding="utf-8"), preexisting)

            # Graduation still permits multiple verified models from the same provider & family!
            dry = onboard_models_from_warehouse(
                workspace_root=ws,
                analytics_db_path=db_path,
                min_samples=3,
                min_pass_rate=0.85,
                apply=False,
            )
            self.assertEqual(dry["candidate_count"], 2)

    def test_lpt_sharding_suppresses_passing_stdout_on_failure_and_profiles_top_slowest(
        self,
    ) -> None:
        timings = {
            "tests/test_a.py": 10.0,
            "tests/test_b.py": 9.0,
            "tests/test_c.py": 2.0,
            "tests/test_d.py": 1.0,
        }
        shards = quiet_checks_parallel.partition_test_modules(
            list(timings.keys()), 2, timings=timings
        )
        loads = [sum(timings[m] for m in shard) for shard in shards]
        self.assertEqual(sorted(loads), [11.0, 11.0])

        def _fake_runner(
            argv: Sequence[str],
            _cwd: Path,
            _env: Mapping[str, str],
            *,
            timeout: float | None = None,
        ) -> subprocess.CompletedProcess[str]:
            _ = timeout
            if "tests/test_bad.py" in argv:
                return subprocess.CompletedProcess(list(argv), 1, "BAD_SHARD_OUT", "BAD_TRACEBACK")
            return subprocess.CompletedProcess(
                list(argv), 0, "PASSING_NOISE_SHOULD_HIDE", "Ran 4 tests in 0.02s\n\nOK\n"
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tpath = root / "ledger" / "test_timings.json"
            proc = quiet_checks_parallel.run_parallel_coverage_tests(
                python_exe="python",
                repo_root=root,
                env={},
                fail_under=80,
                workers=2,
                runner=_fake_runner,  # type: ignore[arg-type]
                modules=["tests/test_good.py", "tests/test_bad.py"],
                emit_progress=False,
                timings_path=tpath,
                record_timings=False,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("BAD_TRACEBACK", proc.stderr)
            self.assertNotIn("PASSING_NOISE_SHOULD_HIDE", proc.stderr)
            self.assertNotIn("PASSING_NOISE_SHOULD_HIDE", proc.stdout)

            quiet_checks_timings.save_test_timings(tpath, timings)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = quiet_checks.main(["--profile-tests"], repo_root=root)
            self.assertEqual(rc, 0)
            self.assertIn("tests/test_a.py", buf.getvalue())
            self.assertIn("10.00s", buf.getvalue())

        # Sysmon probe returns () cleanly when unsupported, and --core=sysmon when supported.
        no_sysmon = quiet_checks_timings.detect_coverage_core_args(
            "python",
            Path("."),
            {},
            version_info=(3, 11),
        )
        self.assertEqual(no_sysmon, ())
        with tempfile.TemporaryDirectory() as tmp:
            yes_sysmon = quiet_checks_timings.detect_coverage_core_args(
                "python",
                Path(tmp),
                {},
                version_info=(3, 14),
                runner=lambda a, _c, _e: subprocess.CompletedProcess(list(a), 0, "--core=CORE", ""),
            )
            self.assertEqual(yes_sysmon, ("--core=sysmon",))


class TestWorkstream345DiscoveryBadgeAndQuietCli(unittest.TestCase):
    """Verify honest discovery partitioning, README badge/OIDC, and quiet CLI summaries."""

    def test_cloud_discovery_partitions_mutually_exclusively_and_excludes_non_chat_samples(
        self,
    ) -> None:
        models_cat = {
            "models": [
                _slot(
                    "synth_prov_slot",
                    provider="synth_cloud",
                    endpoint_url="https://cloud.invalid/v1",
                    upstream_model="synth/cataloged-chat",
                )
            ]
        }
        resolver = EnvSecretResolver(env_getter=lambda _k: "synth-secret")
        discovered_payload = {
            "data": [
                {"id": "synth/cataloged-chat", "type": "chat"},
                {"id": "synth/retired-chat", "type": "chat"},
                {"id": "synth/meta-tts", "endpoints": ["/v1/audio/speech"]},
                {"id": "synth/pattern-guard-v1"},
                {"id": "synth/pattern-embed-v2"},
                {"id": "synth/pattern-fim-coder"},
                {"id": "synth/watchlisted-chat"},
                {"id": "synth/runtime-excluded-chat"},
                {"id": "synth/already-eval-chat"},
                {"id": "synth/truly-untested-chat"},
            ]
        }

        def _probe(_u: str, _h: Any, _t: int) -> HttpTransportResponse:
            return HttpTransportResponse(200, json.dumps(discovered_payload), {}, latency_ms=5)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            retired_p = root / "models_retired.json"
            retired_p.write_text(
                json.dumps(
                    {
                        "retired_models": [
                            {
                                "slot_id": "old",
                                "provider": "synth_cloud",
                                "upstream_model": "synth/retired-chat",
                                "retired_reason": "deprecated",
                                "retired_at": "2026-01-01",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            wl_p = root / "model_watchlist.json"
            wl = load_model_watchlist(wl_p)
            record_watchlist_outage(
                wl, provider="synth_cloud", upstream_model="synth/watchlisted-chat", now=100.0
            )
            save_model_watchlist(wl_p, wl)

            es_p = root / "explore_state.json"
            es = load_explore_state(es_p)
            record_runtime_exclusion(
                es, provider="synth_cloud", upstream_model="synth/runtime-excluded-chat", now=100.0
            )
            save_explore_state(es_p, es)

            db_p = root / "eval_warehouse.sqlite"
            _seed_warehouse(
                db_p,
                [
                    (
                        "synth_prov_slot",
                        "synth_cloud",
                        "synth/already-eval-chat",
                        "already-eval-chat",
                        4,
                        0.9,
                        "2026-12-20T00:00:00Z",
                    )
                ],
            )
            rep = discover_cloud_provider_models(
                models_cat,
                secret_resolver=resolver,
                secrets_catalog={"adapters": [{"id": "local_env", "status": "active"}]},
                retired_models_path=retired_p,
                cache_path=root / "provider_models_cache.json",
                watchlist_path=wl_p,
                explore_state_path=es_p,
                analytics_db_path=db_p,
                probe_transport=_probe,
                clock=lambda: 1000.0,
            )
            row = rep["providers"][0]
            self.assertEqual(row["discovered_count"], 10)
            self.assertEqual(row["cataloged_count"], 1)
            self.assertEqual(row["retired_count"], 1)
            self.assertEqual(row["deferred_non_chat_count"], 4)
            self.assertEqual(row["watchlisted_or_excluded_count"], 2)
            self.assertEqual(row["already_evaluated_count"], 1)
            self.assertEqual(row["untested_chat_count"], 1)
            self.assertEqual(row["sample_untested_chat_models"], ["synth/truly-untested-chat"])
            self.assertEqual(row["sample_new_models"], ["synth/truly-untested-chat"])
            self.assertEqual(
                row["cataloged_count"]
                + row["retired_count"]
                + row["deferred_non_chat_count"]
                + row["watchlisted_or_excluded_count"]
                + row["already_evaluated_count"]
                + row["untested_chat_count"],
                row["discovered_count"],
            )
            compact = format_provider_discovery_line(rep)
            assert compact is not None
            self.assertIn("10 discovered", compact)
            self.assertIn("1 untested chat", compact)
            self.assertIn("--show-discovered", compact)
            self.assertEqual(len(compact.splitlines()), 1)
            self.assertEqual(negative_framing_detector(compact), [])

            expanded = format_provider_discovery_line(rep, show_discovered=True)
            assert expanded is not None
            self.assertIn("synth/truly-untested-chat", expanded)
            self.assertNotIn("synth/pattern-guard-v1", expanded)

            doc_card = format_doctor_summary(
                {"status": "ready", "provider_model_discovery": rep}, show_discovered=False
            )
            self.assertIn("--show-discovered", doc_card)
            args_doc = build_unified_cli_parser().parse_args(["doctor", "--show-discovered"])
            self.assertIn("--show-discovered", doctor_argv(args_doc))

    def test_quiet_cli_quota_collapse_onboard_gates_capture_and_readme_badge(self) -> None:
        idle_report: dict[str, Any] = {
            "status": "ok",
            "agreement_status": "agreed",
            "drafter": {"model_id": "s1", "status": "ok", "output_text": "ok"},
            "mismatch_checker": {"model_id": "s2", "status": "ok", "output_text": "ok"},
            "quota_governor": {
                "pools": [
                    {"pool_key": "p1", "concurrency": 2, "cooldown_seconds": 0},
                    {"pool_key": "p2", "concurrency": 2, "cooldown_seconds": 0},
                ],
                "buckets": [],
                "slot_cooldowns": [],
            },
        }
        compact_card = format_model_check_summary(idle_report)
        self.assertIn("Quota governor: 2 pool(s) clear (0 cooling)", compact_card)
        self.assertNotIn("- pool p1:", compact_card)
        verbose_card = format_model_check_summary(idle_report, verbose=True)
        self.assertIn("- pool p1:", verbose_card)

        cooling_report = {
            **idle_report,
            "quota_governor": {
                "pools": [{"pool_key": "p1", "concurrency": 1, "cooldown_seconds": 15}],
                "buckets": [],
                "slot_cooldowns": [],
            },
        }
        self.assertIn("- pool p1:", format_model_check_summary(cooling_report))

        # onboard-model _default_gates_runner captures PASS noise into one concise line.
        buf = io.StringIO()
        with (
            patch(
                "adapters.onboarding_parts.model_onboard_pr.run_gates_from_catalog",
                side_effect=lambda **_kw: (print("PASS g1\nPASS g2\nPASS g3"), 0)[1],
            ),
            redirect_stdout(buf),
        ):
            hits = _default_gates_runner(Path("."))
        self.assertEqual(hits, [])
        self.assertEqual(buf.getvalue().strip(), "Deterministic gates: 3 passed (0 hits)")

        # reflect_readme refreshes coverage badge from public_snapshot.json and gates.yml has OIDC
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap = root / "public_snapshot.json"
            snap.write_text(
                json.dumps(
                    {
                        "release_tag": "v0.1.0",
                        "commit_sha": "abc1234",
                        "catalog_counts": {"gates": 57},
                        "ci_surface": {
                            "deterministic_gate_count": 46,
                            "unit_test_count": 700,
                            "coverage_pct": 89.4,
                            "golden_trajectories_passed": 11,
                            "golden_trajectories_total": 11,
                            "gate_ratchet_promotable": 2,
                            "gate_ratchet_total": 2,
                        },
                        "verified_eval_summary": {"verified_runs_total": 100},
                    }
                ),
                encoding="utf-8",
            )
            badge = render_coverage_badge(snap)
            assert badge is not None
            self.assertIn("Coverage-89.4%25-2ea44f", badge)
            self.assertNotIn("unknown", badge.lower())
            readme = root / "README.md"
            readme.write_text(
                "[![Codecov](https://codecov.io/gh/x/y/graph/badge.svg)](https://codecov.io)\n"
                "<!-- BEGIN_REFLECT_STATUS -->\nold\n<!-- END_REFLECT_STATUS -->\n",
                encoding="utf-8",
            )
            gates_cat = root / "gates.json"
            gates_cat.write_text(json.dumps({"gates": [{"status": "active"}]}), encoding="utf-8")
            apply_reflection(str(gates_cat), str(readme), "reflect_status", snapshot_path=snap)
            refreshed = readme.read_text(encoding="utf-8")
            self.assertIn("Coverage-89.4%25-2ea44f", refreshed)
            self.assertNotIn("codecov.io/gh/x/y", refreshed)

        wf_text = Path(".github/workflows/gates.yml").read_text(encoding="utf-8")
        self.assertIn("id-token: write", wf_text)
        self.assertIn("use_oidc: true", wf_text)
        self.assertIn("secrets.CODECOV_TOKEN", wf_text)


if __name__ == "__main__":
    unittest.main()
