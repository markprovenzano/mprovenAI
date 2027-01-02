"""Synthetic tests for provider-header waits, discovery URLs, roster labels, and parallel checks."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.contract_parts.modality_metadata import classify_modality_from_metadata
from adapters.contracts import EnvSecretResolver, SecretResolverRegistry
from adapters.onboarding_parts.discovery_url_probe import probe_models_discovery_url
from adapters.onboarding_parts.local_roster_hygiene import (
    LocalRosterHygienePolicy,
    inspect_local_ollama_roster_hygiene,
)
from adapters.onboarding_parts.provider_discovery import discover_cloud_provider_models
from adapters.quota import QuotaGovernor
from adapters.quota_parts.admission import TelemetryAdmissionController
from adapters.quota_parts.admission_policy import AdmissionPolicy
from adapters.quota_parts.buckets import derive_bucket_key, derive_pool_key
from adapters.quota_parts.policy import load_active_aimd_policy
from adapters.transport import GenericCatalogModelAdapter, HttpTransportResponse
from adapters.transport_parts.parsing import (
    _extract_discovered_model_ids,
    _extract_discovered_model_metadata,
)
from scripts import quiet_checks, quiet_checks_parallel

_SYNTH_ACCOUNT = "".join(["synth-acct-", "c" * 16])
_SYNTH_TOKEN = "".join(["synth-tok-", "d" * 16])
_SYNTH_DISCOVERY = "https://synth-edge.invalid/v4/accounts/{account_id}/ai/models/search"
_UUID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _synth_slot() -> dict[str, Any]:
    return {
        "model_id": "synth_edge_cloud",
        "provider": "synth_edge",
        "adapter_type": "openai_compatible",
        "endpoint_url": "https://synth-edge.invalid/v4/accounts/{account_id}/ai/v1",
        "endpoint_secret_vars": {
            "account_id": "secret://local_env/workspace/synth_edge_account_id"
        },
        "models_discovery_url": _SYNTH_DISCOVERY,
        "secret_ref": "secret://local_env/workspace/synth_edge_api_token",
        "upstream_model": "synth-model-70b-fast",
        "api_path": "/chat/completions",
        "health_paths": ["/models"],
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "privacy_tier": "cloud_zero_retention",
        "timeout_seconds": 30,
        "status": "active",
    }


def _resolver() -> Any:
    env = {
        "MPROVENAI_SECRET_WORKSPACE_SYNTH_EDGE_ACCOUNT_ID": _SYNTH_ACCOUNT,
        "MPROVENAI_SECRET_WORKSPACE_SYNTH_EDGE_API_TOKEN": _SYNTH_TOKEN,
    }
    return SecretResolverRegistry([EnvSecretResolver(env_getter=env.get)])


def _result_envelope() -> str:
    return json.dumps(
        {
            "result": [
                {
                    "id": _UUID,
                    "name": "@cf/synth/chat-fast",
                    "task": {"name": "Text Generation"},
                },
                {
                    "id": "bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee",
                    "name": "synth-org/embed-mini",
                    "task": {"name": "Text Embeddings"},
                },
            ]
        }
    )


class TestProviderHeaderExactWaitAndFallbackDecay(unittest.TestCase):
    """Honor live provider-header waits and decay headerless catalog_fallback lockouts."""

    def test_provider_header_wait_stays_exact_while_catalog_fallback_decays(self) -> None:
        now_box = [1_800_000_000.0]
        slot = {
            "model_id": "synth_fast_cloud",
            "provider": "synth_fast",
            "endpoint_url": "https://synth-fast.invalid/v1",
            "secret_ref": "secret://local_env/workspace/synth_fast_key",
            "upstream_model": "synth-fast-120b",
            "privacy_tier": "cloud_zero_retention",
        }
        bkey = derive_bucket_key(
            provider="synth_fast",
            endpoint_url=slot["endpoint_url"],
            secret_ref=slot["secret_ref"],
            quota_bucket_key=None,
        )
        pkey = derive_pool_key(
            provider="synth_fast",
            endpoint_url=slot["endpoint_url"],
            secret_ref=slot["secret_ref"],
            quota_pool_key=None,
        )
        policy = AdmissionPolicy(
            single_429_max_lockout_seconds=300.0,
            multi_429_max_lockout_seconds=900.0,
            daily_quota_reprobe_interval_seconds=1800.0,
            daily_header_min_seconds=3600.0,
            reprobe_max_in_flight=1,
        )
        header_state = {
            "version": 1,
            "buckets": {
                bkey: {
                    "concurrency": 1,
                    "cooldown_until": now_box[0] + 43_933.0,
                    "header_reset_until": now_box[0] + 43_933.0,
                    "headroom_reset_at": now_box[0] + 43_933.0,
                    "quota_source": "provider_header",
                    "consecutive_pressure": 2,
                    "quota_cap_scope": "daily_quota_cap",
                }
            },
            "pools": {
                pkey: {
                    "concurrency": 1,
                    "cooldown_until": now_box[0] + 43_933.0,
                    "header_reset_until": now_box[0] + 43_933.0,
                    "headroom_reset_at": now_box[0] + 43_933.0,
                    "quota_source": "provider_header",
                    "consecutive_pressure": 2,
                    "quota_cap_scope": "daily_quota_cap",
                }
            },
            "slot_cooldowns": {},
        }
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "quota_state.json"
            state_path.write_text(json.dumps(header_state), encoding="utf-8")
            gov = QuotaGovernor(
                load_active_aimd_policy(), state_path=state_path, clock=lambda: now_box[0]
            )
            ctrl = TelemetryAdmissionController(
                governor=gov, policy=policy, clock=lambda: now_box[0]
            )
            blocked = ctrl.admit(slot)
            self.assertFalse(blocked.admitted)
            self.assertGreaterEqual(blocked.remaining_seconds, 43_000.0)
            now_box[0] += 1801.0
            still = ctrl.admit(slot)
            self.assertFalse(still.admitted)
            self.assertGreaterEqual(still.remaining_seconds, 42_000.0)

            fallback = json.loads(json.dumps(header_state))
            for scope in ("buckets", "pools"):
                key = bkey if scope == "buckets" else pkey
                fallback[scope][key]["quota_source"] = "catalog_fallback"
                fallback[scope][key]["header_reset_until"] = 0.0
                fallback[scope][key]["cooldown_until"] = now_box[0] + 43_933.0
            state_path.write_text(json.dumps(fallback), encoding="utf-8")
            gov_f = QuotaGovernor(
                load_active_aimd_policy(), state_path=state_path, clock=lambda: now_box[0]
            )
            ctrl_f = TelemetryAdmissionController(
                governor=gov_f, policy=policy, clock=lambda: now_box[0]
            )
            decayed = ctrl_f.admit(slot)
            self.assertFalse(decayed.admitted)
            self.assertLessEqual(decayed.remaining_seconds, 1800.0)


class TestModelsDiscoveryUrlAndResultEnvelope(unittest.TestCase):
    """Probe models_discovery_url with interpolation, scrubbing, and result-envelope parsing."""

    def test_discovery_url_interpolation_scrubbing_and_uuid_name_task_parsing(self) -> None:
        slot = _synth_slot()
        probed: list[str] = []

        def fake_probe(url: str, _headers: Any, _timeout: int) -> HttpTransportResponse:
            probed.append(url)
            return HttpTransportResponse(
                status_code=200, body=_result_envelope(), headers={}, latency_ms=9
            )

        adapter = GenericCatalogModelAdapter.for_catalog_models(
            {"models": [slot]}, http_probe=fake_probe
        )
        report = probe_models_discovery_url(
            adapter,
            slot,
            secret_resolver=_resolver(),
            environment="local",
            timeout_seconds=5,
            probe_transport=fake_probe,
        )
        self.assertIsNotNone(report)
        assert report is not None
        self.assertTrue(report["reachable"])
        self.assertEqual(report["url"], _SYNTH_DISCOVERY)
        self.assertTrue(any(_SYNTH_ACCOUNT in url for url in probed))
        dumped = json.dumps(report)
        self.assertNotIn(_SYNTH_ACCOUNT, dumped)
        self.assertNotIn(_SYNTH_TOKEN, dumped)
        self.assertEqual(
            _extract_discovered_model_ids(_result_envelope()),
            ["@cf/synth/chat-fast", "synth-org/embed-mini"],
        )
        meta = _extract_discovered_model_metadata(_result_envelope())
        self.assertEqual(meta["@cf/synth/chat-fast"]["task_name"], "text generation")
        self.assertEqual(
            classify_modality_from_metadata(meta["synth-org/embed-mini"]),
            "embeddings",
        )

        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "provider_models_cache.json"
            disc = discover_cloud_provider_models(
                {"models": [slot]},
                secret_resolver=_resolver(),
                cache_path=cache_path,
                probe_transport=fake_probe,
                refresh=True,
            )
            raw_cache = cache_path.read_text(encoding="utf-8")
            self.assertNotIn(_SYNTH_ACCOUNT, raw_cache)
            self.assertIn("{account_id}", raw_cache)
            self.assertNotIn(_SYNTH_ACCOUNT, json.dumps(disc))
            self.assertIn("@cf/synth/chat-fast", json.dumps(disc))


class TestRosterOnboardCandidateLabel(unittest.TestCase):
    """Classify unreferenced high-pass heavy tags as onboard candidates."""

    def test_unreferenced_high_pass_heavy_tag_is_onboard_candidate(self) -> None:
        models = {
            "models": [
                {
                    "model_id": "synth_local_default",
                    "provider": "local_gpu",
                    "upstream_model": "synth-runtime-ref:24b",
                    "status": "active",
                }
            ]
        }
        fb = {
            "slot_outcomes": {
                "local_synth_heavy": {
                    "upstream_model": "synth-heavy-accurate:32b",
                    "sample_count": 8,
                    "pass_rate": 1.0,
                    "warm_p50_ms": 28000,
                }
            }
        }
        local_disc = {
            "any_reachable": True,
            "discovered_models": ["synth-heavy-accurate:32b"],
            "resolved_local_models": {"synth_local_default": "synth-runtime-ref:24b"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            fb_path = Path(tmp) / "routing_feedback.json"
            fb_path.write_text(json.dumps(fb), encoding="utf-8")
            report = inspect_local_ollama_roster_hygiene(
                Path("."),
                models_catalog=models,
                onboarding_profiles={"profiles": []},
                local_discovery=local_disc,
                routing_feedback_path=fb_path,
                policy=LocalRosterHygienePolicy(
                    min_samples_for_advisory=3,
                    high_pass_keep_floor=0.85,
                    slow_warm_p50_ms_ceiling=12000,
                ),
            )
        row = report["tags"][0]
        self.assertIn("Onboard candidate (passing unreferenced)", row["advisory"])
        self.assertFalse(row["prune_candidate"])


class TestParallelCoverageShardRunner(unittest.TestCase):
    """Partition tests across isolated coverage workers and combine the shards."""

    def test_parallel_runner_isolates_coverage_files_and_combines(self) -> None:
        self.assertEqual(quiet_checks_parallel.default_worker_count(8), 4)
        self.assertEqual(quiet_checks_parallel.default_worker_count(1), 1)
        shards = quiet_checks_parallel.partition_test_modules(
            ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"], 2
        )
        self.assertEqual(len(shards), 2)
        self.assertEqual(sum(len(item) for item in shards), 3)

        seen_cov: list[str] = []
        seen_cmds: list[tuple[str, ...]] = []

        def fake_runner(
            argv: Sequence[str], _cwd: Path, env: Mapping[str, str]
        ) -> subprocess.CompletedProcess[str]:
            seen_cmds.append(tuple(argv))
            if "run" in argv and "coverage" in argv:
                seen_cov.append(str(env.get("COVERAGE_FILE") or ""))
                self.assertNotIn("MPROVENAI_LOCAL_MODEL", env)
                return subprocess.CompletedProcess(
                    list(argv), 0, "", "Ran 3 tests in 0.04s\n\nOK\n"
                )
            if "combine" in argv:
                return subprocess.CompletedProcess(list(argv), 0, "Combined coverage\n", "")
            return subprocess.CompletedProcess(list(argv), 0, "TOTAL 10 1 90%\n", "")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            (root / "tests" / "test_alpha.py").write_text("# synth\n", encoding="utf-8")
            (root / "tests" / "test_beta.py").write_text("# synth\n", encoding="utf-8")
            env = quiet_checks.build_check_env(
                root, base_env={"MPROVENAI_LOCAL_MODEL": "canary-local-model"}
            )
            proc = quiet_checks_parallel.run_parallel_coverage_tests(
                python_exe="python",
                repo_root=root,
                env=quiet_checks.scrub_live_env_overrides(env),
                fail_under=80,
                workers=2,
                runner=fake_runner,
            )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(len(seen_cov), 2)
        self.assertEqual(len(set(seen_cov)), 2)
        self.assertTrue(any("combine" in cmd for cmd in seen_cmds))
        self.assertTrue(any("report" in cmd for cmd in seen_cmds))
        self.assertIn("Ran 6 tests", proc.stdout)
        self.assertIn("90%", proc.stdout)
