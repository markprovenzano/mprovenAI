"""Synthetic tests for compute-cloud routing and runtime isolation fixes."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from collections.abc import Sequence
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters.eval_parts.cli import _benchmark_trace_target
from adapters.eval_parts.cli import main as eval_sweep_main
from adapters.model_check_parts.cli import main as model_check_cli_main
from adapters.model_check_parts.doctor_summary import format_doctor_summary
from adapters.model_check_parts.feedback_routing import rank_candidates_with_feedback
from adapters.model_check_parts.model_lineage import normalize_model_lineage
from adapters.pipeline_parts.routing import select_pipeline_route
from adapters.quota_parts.admission import TelemetryAdmissionController
from adapters.quota_parts.compute_cloud import (
    compute_candidate_cloud_score,
    rank_slots_with_compute_cloud,
    resolve_lineage_host_alternatives,
)
from adapters.quota_parts.compute_cloud_bench import (
    build_provider_model_bench,
    format_compute_cloud_bench,
)
from adapters.quota_parts.compute_cloud_policy import load_compute_cloud_policy
from adapters.secret_parts.bitwarden import (
    BitwardenCommandResult,
    BitwardenSecretResolver,
    _run_bitwarden_cli,
    clear_cache,
    session_fingerprint,
)
from scripts import quiet_checks

from mprovenAI.harness.gates import negative_framing_detector

_SYNTH_TOKEN = "".join(["synth-tok-", "a" * 16])


def _slot(slot_id: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "model_id": slot_id,
        "provider": "synth-prov-alpha",
        "endpoint_url": "https://synth-alpha.invalid/v1",
        "upstream_model": "synth-org/synth-alpha-7b",
        "secret_ref": "secret://local_env/workspace/synth_key_a",
        "privacy_tier": "cloud_zero_retention",
        "rpm_limit": 30,
        "status": "active",
        "quota_pool_key": f"synth-pool-{slot_id}",
    }
    base.update(overrides)
    return base


class TestComputeCloudRoutingAndRuntimeIsolation(unittest.TestCase):
    """Cover live trace defaults, vault isolation, headroom routing, and doctor bench."""

    def setUp(self) -> None:
        clear_cache()

    def tearDown(self) -> None:
        clear_cache()

    def test_live_cli_default_trajectory_log_and_opt_out(self) -> None:
        live_ledger = Path("ledger/eval_traces.jsonl")
        before = live_ledger.read_bytes() if live_ledger.is_file() else None
        self.assertIsNone(_benchmark_trace_target(None))
        self.assertEqual(_benchmark_trace_target("synth/custom.jsonl"), "synth/custom.jsonl")
        with patch.dict(os.environ, {"MPROVEN_EVAL_TRACE_PATH": ""}, clear=False):
            sys.modules.pop("unittest", None)
            try:
                self.assertEqual(
                    _benchmark_trace_target(None), str(Path("ledger/eval_traces.jsonl"))
                )
                self.assertIsNone(_benchmark_trace_target(None, no_trajectory_log=True))
            finally:
                sys.modules["unittest"] = unittest
        captured: dict[str, Any] = {}

        def _runner(**kwargs: Any) -> dict[str, Any]:
            captured.update(kwargs)
            return {"status": "ok", "catalogs_mutated": False}

        with tempfile.TemporaryDirectory() as tmp:
            explicit = str(Path(tmp) / "synth_traces.jsonl")
            with redirect_stdout(io.StringIO()):
                rc = eval_sweep_main(["--trajectory-log", explicit, "--json"], sweep_runner=_runner)
            self.assertEqual((rc, captured.get("trajectory_log_path")), (0, explicit))
            captured.clear()
            with redirect_stdout(io.StringIO()):
                eval_sweep_main(["--no-trajectory-log", "--json"], sweep_runner=_runner)
            self.assertIsNone(captured.get("trajectory_log_path"))
        after = live_ledger.read_bytes() if live_ledger.is_file() else None
        self.assertEqual(before, after)

    def test_bitwarden_fail_fast_cache_and_offline_isolation(self) -> None:
        seen: dict[str, Any] = {}

        def fake_run(args: Sequence[str], **kwargs: Any) -> Any:
            seen["args"], seen["stdin"] = list(args), kwargs.get("stdin")
            return type("P", (), {"returncode": 1, "stdout": "", "stderr": "locked"})()

        with patch("adapters.secret_parts.bitwarden.live_secret") as live:
            live.side_effect = lambda name: {
                "shutil": type("S", (), {"which": staticmethod(lambda _n: "bw")})(),
                "subprocess": type(
                    "P",
                    (),
                    {"run": staticmethod(fake_run), "DEVNULL": -3, "TimeoutExpired": TimeoutError},
                )(),
            }[name]
            _run_bitwarden_cli(["status"])
        self.assertIn("--nointeraction", seen["args"])
        self.assertEqual(seen["stdin"], -3)
        calls = {"n": 0}

        def runner(_args: Sequence[str]) -> BitwardenCommandResult:
            calls["n"] += 1
            payload = {"login": {"password": _SYNTH_TOKEN}}
            return BitwardenCommandResult(0, json.dumps(payload), "")

        resolver = BitwardenSecretResolver(
            command_runner=runner, session_getter={"BW_SESSION": "synth-session"}.get
        )
        first = resolver.resolve("secret://bitwarden/workspace/synth_cache_key")
        second = resolver.resolve("secret://bitwarden/workspace/synth_cache_key")
        self.assertEqual((first.reveal(), calls["n"], first is second), (_SYNTH_TOKEN, 1, True))
        self.assertNotIn("synth-session", session_fingerprint("synth-session"))
        clear_cache()
        resolver.resolve("secret://bitwarden/workspace/synth_cache_key")
        self.assertEqual(calls["n"], 2)
        scrubbed = quiet_checks.scrub_live_env_overrides(
            {"BW_SESSION": "synth-session", "PATH": "k"}
        )
        self.assertNotIn("BW_SESSION", scrubbed)
        locked = BitwardenSecretResolver(
            command_runner=lambda _a: BitwardenCommandResult(1, "", "vault locked"),
            session_getter=lambda _k: None,
        )
        with self.assertRaises(PermissionError):
            locked.resolve("secret://bitwarden/workspace/synth_cache_key")
        source = Path("tests/test_local_and_cloud_live_execution.py").read_text(encoding="utf-8")
        self.assertIn("bitwarden_resolver=BitwardenSecretResolver(", source)
        self.assertIn("os_keyring_resolver=OsKeyringSecretResolver(", source)

    def test_headroom_aware_load_spread_efficiency_and_lineage_failover(self) -> None:
        policy = load_compute_cloud_policy()
        assert policy is not None
        low = _slot("synth-slot-low", provider="synth-prov-low", quota_pool_key="synth-pool-low")
        high = _slot(
            "synth-slot-high",
            provider="synth-prov-high",
            endpoint_url="https://synth-high.invalid/v1",
            upstream_model="synth-org/synth-beta-7b",
            quota_pool_key="synth-pool-high",
        )
        by_id = {low["model_id"]: low, high["model_id"]: high}
        stats = {
            "synth-slot-low": {"pass_rate": 0.91, "avg_output_tokens": 240, "latency_ms": 800},
            "synth-slot-high": {"pass_rate": 0.90, "avg_output_tokens": 240, "latency_ms": 800},
        }
        quota = {
            "pools": [
                {"pool_key": "synth-pool-low", "remaining_requests": 3, "limit_requests": 30},
                {"pool_key": "synth-pool-high", "remaining_requests": 27, "limit_requests": 30},
            ]
        }
        ranked, headroom = rank_slots_with_compute_cloud(
            ["synth-slot-low", "synth-slot-high"],
            by_id,
            stats_by_slot=stats,
            quota_state=quota,
            policy=policy,
        )
        self.assertEqual(ranked[0], "synth-slot-high")
        self.assertGreater(headroom["synth-slot-high"], headroom["synth-slot-low"])
        verbose = {
            "synth-slot-low": {"pass_rate": 0.91, "avg_output_tokens": 1024, "latency_ms": 800},
            "synth-slot-high": {"pass_rate": 0.91, "avg_output_tokens": 128, "latency_ms": 800},
        }
        even = {
            "pools": [
                {"pool_key": "synth-pool-low", "remaining_requests": 30, "limit_requests": 30},
                {"pool_key": "synth-pool-high", "remaining_requests": 30, "limit_requests": 30},
            ]
        }
        ranked_eff, _ = rank_slots_with_compute_cloud(
            ["synth-slot-low", "synth-slot-high"],
            by_id,
            stats_by_slot=verbose,
            quota_state=even,
            policy=policy,
        )
        self.assertEqual(ranked_eff[0], "synth-slot-high")
        compact = compute_candidate_cloud_score(
            quality=0.91,
            headroom_ratio=1.0,
            token_efficiency_score=1.0,
            top_quality=0.91,
            policy=policy,
        )
        wordy = compute_candidate_cloud_score(
            quality=0.91,
            headroom_ratio=1.0,
            token_efficiency_score=0.25,
            top_quality=0.91,
            policy=policy,
        )
        self.assertGreater(compact, wordy)
        cooling = _slot(
            "synth-slot-cool",
            provider="synth-prov-cool",
            upstream_model="synth-org/synth-fam-share-7b",
            quota_pool_key="synth-pool-cool",
        )
        alt = _slot(
            "synth-slot-alt",
            provider="synth-prov-alt",
            endpoint_url="https://synth-alt.invalid/v1",
            upstream_model="alt/synth-fam-share-7b-instruct",
            quota_pool_key="synth-pool-alt",
        )
        checker = _slot(
            "synth-slot-check",
            provider="synth-prov-check",
            endpoint_url="https://synth-check.invalid/v1",
            upstream_model="check/synth-fam-other-12b",
            quota_pool_key="synth-pool-check",
        )
        cool_quota = {
            "pools": [
                {"pool_key": "synth-pool-cool", "cooldown_seconds": 30},
                {"pool_key": "synth-pool-alt", "remaining_requests": 20, "limit_requests": 30},
                {"pool_key": "synth-pool-check", "remaining_requests": 20, "limit_requests": 30},
            ]
        }
        route = select_pipeline_route(
            models_catalog={"models": [cooling, alt, checker]},
            ready_slot_ids=["synth-slot-cool", "synth-slot-alt", "synth-slot-check"],
            admission=TelemetryAdmissionController(),
            feedback={
                "slot_outcomes": {
                    "synth-slot-cool": {"pass_rate": 0.95, "sample_count": 4},
                    "synth-slot-alt": {"pass_rate": 0.94, "sample_count": 4},
                    "synth-slot-check": {"pass_rate": 0.93, "sample_count": 4},
                }
            },
            quota_state=cool_quota,
            harnesses_catalog=json.loads(
                Path("catalogs/harnesses.json").read_text(encoding="utf-8")
            ),
        )
        self.assertEqual(route["drafter_slot_id"], "synth-slot-alt")
        self.assertIn("headroom_ratio", route)
        self.assertEqual(route["reviewers"][0]["slot_id"], "synth-slot-check")
        self.assertNotEqual(
            normalize_model_lineage(cooling["upstream_model"]),
            normalize_model_lineage(checker["upstream_model"]),
        )
        alts = resolve_lineage_host_alternatives(
            cooling,
            [cooling, alt, checker],
            headroom_by_slot={
                "synth-slot-cool": 0.0,
                "synth-slot-alt": 0.7,
                "synth-slot-check": 0.7,
            },
        )
        self.assertEqual(alts[0]["slot_id"], "synth-slot-alt")
        ranked_fb = rank_candidates_with_feedback(
            ["synth-slot-cool", "synth-slot-alt", "synth-slot-check"],
            {
                "generated_at_epoch": 1_900_000_000.0,
                "slot_outcomes": {
                    "synth-slot-cool": {"pass_rate": 0.95, "health_status": "healthy"},
                    "synth-slot-alt": {"pass_rate": 0.94, "health_status": "healthy"},
                    "synth-slot-check": {"pass_rate": 0.93, "health_status": "healthy"},
                },
            },
            quota_state=cool_quota,
            models=[cooling, alt, checker],
            now=1_900_000_010.0,
        )
        self.assertEqual(ranked_fb[0], "synth-slot-alt")

    def test_doctor_compute_cloud_plain_english_redacted_and_immutable(self) -> None:
        catalogs_before = {
            p: p.read_bytes() for p in Path("catalogs").rglob("*.json") if p.is_file()
        }
        bench = build_provider_model_bench(
            models_catalog={"models": [_slot("synth-slot-low"), _slot("synth-slot-high")]},
            feedback={"slot_outcomes": {"synth-slot-low": {"pass_rate": 0.8}}},
            quota_state={"pools": []},
            provider_cache_path=Path("ledger/absent_synth_provider_cache.json"),
            warehouse_path=Path("ledger/absent_synth_warehouse.sqlite"),
        )
        self.assertFalse(bench["catalogs_mutated"])
        prose = format_compute_cloud_bench(bench)
        self.assertIn("Compute Cloud Bench", prose)
        self.assertEqual(negative_framing_detector(prose), [])
        report = {
            "status": "ready_cloud_only",
            "ready": True,
            "ready_slots": ["synth-slot-high"],
            "ready_local_slots": [],
            "ready_cloud_slots": ["synth-slot-high"],
            "discovered_local_models": [],
            "default_secret_backend": "os_keyring",
            "slot_diagnostics": [],
            "next_steps": ["Cloud path ready via synth-slot-high."],
            "catalogs_mutated": False,
            "compute_cloud_bench": bench,
        }
        summary = format_doctor_summary(report, show_compute_cloud=True)
        self.assertIn("Catalogs mutated: False", summary)
        self.assertEqual(negative_framing_detector(summary), [])
        buf = io.StringIO()
        with (
            patch("adapters.onboarding.run_runtime_doctor", return_value=report),
            redirect_stdout(buf),
        ):
            rc = model_check_cli_main(["--doctor", "--compute-cloud"])
        cli_text = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("Compute Cloud Bench", cli_text)
        self.assertIn("Catalogs mutated: False", cli_text)
        self.assertEqual(negative_framing_detector(cli_text), [])
        for path, payload in catalogs_before.items():
            self.assertEqual(path.read_bytes(), payload)
