"""Synthetic regression tests for PR #160 workstreams."""

from __future__ import annotations

import io
import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from adapters.cli import run_unified_cli
from adapters.contracts import (
    AdapterTransportError,
    EnvSecretResolver,
    SecretResolverRegistry,
    build_model_request_from_catalog,
)
from adapters.eval_parts.scoring.public_snapshot import export_public_snapshot
from adapters.model_check_parts.runner import run_model_check
from adapters.onboarding_parts.discovery import run_runtime_doctor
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

from mprovenAI.harness.catalog_hygiene_checks.normalization import validate_catalog_normalization
from mprovenAI.harness.code_check_rules.model_readiness import model_activation_check
from mprovenAI.harness.validate import load_schema, validate_payload

_SYNTH_ACCOUNT_SECRET = "".join(["synth-acct-", "a" * 16])
_SYNTH_API_SECRET = "".join(["synth-tok-", "b" * 16])
_SYNTH_TEMPLATE_EP = "https://synth-edge.invalid/v4/accounts/{account_id}/ai/v1"


def _synth_cloud_slot() -> dict[str, Any]:
    return {
        "model_id": "synth_edge_cloud",
        "provider": "synth_edge",
        "adapter_type": "openai_compatible",
        "endpoint_url": _SYNTH_TEMPLATE_EP,
        "endpoint_secret_vars": {
            "account_id": "secret://local_env/workspace/synth_edge_account_id"
        },
        "secret_ref": "secret://local_env/workspace/synth_edge_api_token",
        "upstream_model": "synth-model-70b-fast",
        "api_path": "/chat/completions",
        "health_paths": ["/models"],
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "fallback_chain": [],
        "context_window": 32768,
        "max_input_tokens": 28672,
        "max_output_tokens": 4096,
        "supports_structured_outputs": True,
        "supports_tool_calling": True,
        "supports_vision": False,
        "reasoning_effort": "low",
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "tier": "fast",
        "privacy_tier": "cloud_zero_retention",
        "rpm_limit": 30,
        "tpm_limit": 200000,
        "temperature": 0.0,
        "top_p": 1.0,
        "stop_sequences": [],
        "timeout_seconds": 30,
        "status": "active",
    }


def _synth_resolver() -> SecretResolverRegistry:
    env = {
        "MPROVENAI_SECRET_WORKSPACE_SYNTH_EDGE_ACCOUNT_ID": _SYNTH_ACCOUNT_SECRET,
        "MPROVENAI_SECRET_WORKSPACE_SYNTH_EDGE_API_TOKEN": _SYNTH_API_SECRET,
    }
    return SecretResolverRegistry([EnvSecretResolver(env_getter=env.get)])


class TestEndpointSecretVarsAndZeroLeak(unittest.TestCase):
    """Verify runtime URL template interpolation and zero secret leakage across errors/caches."""

    def test_runtime_interpolation_and_zero_leak_across_transport_cache_and_quota(self) -> None:
        slot = _synth_cloud_slot()
        resolver = _synth_resolver()
        seen_urls: list[str] = []

        def fake_transport(
            url: str, _headers: Any, _body: bytes, _timeout: int
        ) -> HttpTransportResponse:
            seen_urls.append(url)
            raise ConnectionError(f"failed connecting to {url} with token {_SYNTH_API_SECRET}")

        adapter = GenericCatalogModelAdapter.for_catalog_models(
            {"models": [slot]}, http_transport=fake_transport
        )
        req = build_model_request_from_catalog(slot, {"step": "ping"})
        with self.assertRaises(AdapterTransportError) as ctx:
            adapter.invoke(req, secret_resolver=resolver)
        self.assertEqual(len(seen_urls), 1)
        self.assertIn(_SYNTH_ACCOUNT_SECRET, seen_urls[0])
        self.assertNotIn(_SYNTH_ACCOUNT_SECRET, str(ctx.exception))
        self.assertNotIn(_SYNTH_ACCOUNT_SECRET, ctx.exception.plain_english_guidance)
        self.assertNotIn(_SYNTH_API_SECRET, str(ctx.exception))

        # model_check error report keeps template request_url and scrubs account_id from error
        mc_report = run_model_check(
            "synth_edge_cloud",
            "Say ok",
            models_catalog={"models": [slot]},
            secret_resolver=resolver,
            http_transport=fake_transport,
            enable_fault_attribution=False,
        )
        self.assertEqual(mc_report["status"], "error")
        self.assertNotIn(_SYNTH_ACCOUNT_SECRET, json.dumps(mc_report))
        self.assertIn("{account_id}", str(mc_report["request_url"]))

        # Discovery cache and doctor stay keyed on unexpanded template URL with zero leaks
        probed_urls: list[str] = []

        def fake_probe(url: str, _headers: Any, _timeout: int) -> HttpTransportResponse:
            probed_urls.append(url)
            body = json.dumps({"data": [{"id": "synth-model-70b-fast"}, {"id": "synth-new-8b"}]})
            return HttpTransportResponse(status_code=200, body=body, headers={}, latency_ms=12)

        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "provider_models_cache.json"
            doctor = run_runtime_doctor(
                {"models": [slot]},
                secret_resolver=resolver,
                local_discovery={"any_reachable": False, "runtimes": [], "discovered_models": []},
                discover_cloud_models=False,
            )
            self.assertIn("synth_edge_cloud", doctor["ready_cloud_slots"])
            self.assertNotIn(_SYNTH_ACCOUNT_SECRET, json.dumps(doctor))
            disc = discover_cloud_provider_models(
                {"models": [slot]},
                slot_diagnostics=doctor["slot_diagnostics"],
                secret_resolver=resolver,
                cache_path=cache_path,
                probe_transport=fake_probe,
                refresh=True,
            )
            self.assertTrue(any(_SYNTH_ACCOUNT_SECRET in u for u in probed_urls))
            raw_cache = cache_path.read_text(encoding="utf-8")
            self.assertNotIn(_SYNTH_ACCOUNT_SECRET, raw_cache)
            self.assertIn("{account_id}", raw_cache)
            self.assertNotIn(_SYNTH_ACCOUNT_SECRET, json.dumps(disc))

        # Quota bucket & pool keys never include resolved account ID
        bkey = derive_bucket_key(
            provider=req.provider,
            endpoint_url=req.endpoint_url,
            secret_ref=req.secret_ref,
            quota_bucket_key=req.quota_bucket_key,
        )
        pkey = derive_pool_key(
            provider=req.provider,
            endpoint_url=req.endpoint_url,
            secret_ref=req.secret_ref,
            quota_pool_key=req.quota_pool_key,
        )
        self.assertNotIn(_SYNTH_ACCOUNT_SECRET, bkey)
        self.assertNotIn(_SYNTH_ACCOUNT_SECRET, pkey)


class TestPersistedHeaderResetDecay(unittest.TestCase):
    """Verify provider_header waits stay exact and headerless lockouts decay cleanly."""

    def test_persisted_43933s_provider_header_wait_is_honored_verbatim(self) -> None:
        now_box = [1_700_000_000.0]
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
        long_reset = now_box[0] + 43_933.0
        persisted = {
            "version": 1,
            "buckets": {
                bkey: {
                    "concurrency": 1,
                    "cooldown_until": now_box[0] + 1800.0,
                    "header_reset_until": long_reset,
                    "headroom_reset_at": long_reset,
                    "quota_source": "provider_header",
                    "consecutive_pressure": 2,
                    "quota_cap_scope": "daily_quota_cap",
                }
            },
            "pools": {
                pkey: {
                    "concurrency": 1,
                    "cooldown_until": now_box[0] + 1800.0,
                    "header_reset_until": long_reset,
                    "headroom_reset_at": long_reset,
                    "quota_source": "provider_header",
                    "consecutive_pressure": 2,
                    "quota_cap_scope": "daily_quota_cap",
                }
            },
            "slot_cooldowns": {},
        }
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "quota_state.json"
            state_path.write_text(json.dumps(persisted), encoding="utf-8")
            gov = QuotaGovernor(
                load_active_aimd_policy(), state_path=state_path, clock=lambda: now_box[0]
            )
            adm_policy = AdmissionPolicy(
                single_429_max_lockout_seconds=300.0,
                multi_429_max_lockout_seconds=900.0,
                daily_quota_reprobe_interval_seconds=1800.0,
                daily_header_min_seconds=3600.0,
                reprobe_max_in_flight=1,
            )

            status = gov.status()
            self.assertGreaterEqual(status["buckets"][0]["cooldown_seconds"], 43_000.0)
            self.assertGreaterEqual(status["pools"][0]["cooldown_seconds"], 43_000.0)

            ctrl = TelemetryAdmissionController(
                governor=gov, policy=adm_policy, clock=lambda: now_box[0]
            )
            dec_cooling = ctrl.admit(slot)
            self.assertFalse(dec_cooling.admitted)
            self.assertEqual(dec_cooling.reason, "pool_cooling")
            self.assertGreaterEqual(dec_cooling.remaining_seconds, 43_000.0)
            reloaded = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertGreaterEqual(
                reloaded["pools"][pkey]["header_reset_until"], now_box[0] + 43_000.0
            )

            now_box[0] += 1801.0
            still_cooling = ctrl.admit(slot)
            self.assertFalse(still_cooling.admitted)
            self.assertGreaterEqual(still_cooling.remaining_seconds, 42_000.0)

            now_box[0] += 42_200.0
            first = ctrl.admit(slot)
            self.assertTrue(first.admitted)
            self.assertTrue(first.is_reprobe)
            with ctrl.lease(slot, decision=first):
                second = ctrl.admit(slot)
                self.assertFalse(second.admitted)
                self.assertEqual(second.reason, "reprobe_in_flight")

    def test_headerless_catalog_fallback_multi_hour_lockout_decays_to_reprobe_interval(
        self,
    ) -> None:
        now_box = [1_700_100_000.0]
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
        persisted = {
            "version": 1,
            "buckets": {
                bkey: {
                    "concurrency": 1,
                    "cooldown_until": now_box[0] + 43_933.0,
                    "header_reset_until": 0.0,
                    "quota_source": "catalog_fallback",
                    "consecutive_pressure": 3,
                    "quota_cap_scope": "daily_quota_cap",
                }
            },
            "pools": {
                pkey: {
                    "concurrency": 1,
                    "cooldown_until": now_box[0] + 43_933.0,
                    "header_reset_until": 0.0,
                    "quota_source": "catalog_fallback",
                    "consecutive_pressure": 3,
                    "quota_cap_scope": "daily_quota_cap",
                }
            },
            "slot_cooldowns": {},
        }
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "quota_state.json"
            state_path.write_text(json.dumps(persisted), encoding="utf-8")
            gov = QuotaGovernor(
                load_active_aimd_policy(), state_path=state_path, clock=lambda: now_box[0]
            )
            adm_policy = AdmissionPolicy(
                single_429_max_lockout_seconds=300.0,
                multi_429_max_lockout_seconds=900.0,
                daily_quota_reprobe_interval_seconds=1800.0,
                daily_header_min_seconds=3600.0,
                reprobe_max_in_flight=1,
            )
            status = gov.status()
            self.assertLessEqual(status["pools"][0]["cooldown_seconds"], 1800.0)
            ctrl = TelemetryAdmissionController(
                governor=gov, policy=adm_policy, clock=lambda: now_box[0]
            )
            blocked = ctrl.admit(slot)
            self.assertFalse(blocked.admitted)
            self.assertLessEqual(blocked.remaining_seconds, 1800.0)
            now_box[0] += 1801.0
            first = ctrl.admit(slot)
            self.assertTrue(first.admitted and first.is_reprobe)
            with ctrl.lease(slot, decision=first):
                second = ctrl.admit(slot)
                self.assertEqual((second.admitted, second.reason), (False, "reprobe_in_flight"))


class TestLocalRosterHygieneProtections(unittest.TestCase):
    """Verify utility, under-sampled/passing, and high-pass heavy tag protections."""

    def test_roster_hygiene_protects_utility_undersampled_onboard_and_heavy(
        self,
    ) -> None:
        models = {
            "models": [
                {
                    "model_id": "synth_local_default",
                    "provider": "local_gpu",
                    "adapter_type": "ollama",
                    "endpoint_url": "http://127.0.0.1:11434/v1",
                    "upstream_model": "synth-ref-base:14b",
                    "privacy_tier": "local_only",
                    "status": "active",
                }
            ]
        }
        fb = {
            "slot_outcomes": {
                "local_synth_a": {
                    "upstream_model": "synth-passing-new:20b",
                    "sample_count": 2,
                    "pass_rate": 1.0,
                    "warm_p50_ms": 4200,
                },
                "local_synth_b": {
                    "upstream_model": "synth-heavy-accurate:32b",
                    "sample_count": 5,
                    "pass_rate": 0.92,
                    "warm_p50_ms": 24000,
                },
                "local_synth_e": {
                    "upstream_model": "synth-heavy-referenced:32b",
                    "sample_count": 5,
                    "pass_rate": 0.93,
                    "warm_p50_ms": 25000,
                },
                "local_synth_c": {
                    "upstream_model": "synth-runtime-ref:24b",
                    "sample_count": 4,
                    "pass_rate": 0.75,
                    "warm_p50_ms": 22000,
                },
                "local_synth_d": {
                    "upstream_model": "synth-weak-slow:70b",
                    "sample_count": 4,
                    "pass_rate": 0.25,
                    "warm_p50_ms": 28000,
                },
            }
        }
        local_disc = {
            "any_reachable": True,
            "discovered_models": [
                "synth-embed-text:latest",
                "synth-zero-sample:8b",
                "synth-passing-new:20b",
                "synth-heavy-accurate:32b",
                "synth-heavy-referenced:32b",
                "synth-runtime-ref:24b",
                "synth-weak-slow:70b",
            ],
            "resolved_local_models": {
                "synth_local_default": "synth-runtime-ref:24b",
                "synth_local_heavy": "synth-heavy-referenced:32b",
            },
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
                    weak_pass_rate_ceiling=0.65,
                    high_pass_keep_floor=0.85,
                    slow_warm_p50_ms_ceiling=12000,
                    keep_top_n_fast_reliable=2,
                ),
            )
        by_tag = {row["tag"]: row for row in report["tags"]}
        self.assertFalse(by_tag["synth-embed-text:latest"]["prune_candidate"])
        self.assertIn("Keep (utility: embeddings)", by_tag["synth-embed-text:latest"]["advisory"])
        self.assertFalse(by_tag["synth-zero-sample:8b"]["prune_candidate"])
        self.assertIn("Keep (under-sampled)", by_tag["synth-zero-sample:8b"]["advisory"])
        self.assertFalse(by_tag["synth-passing-new:20b"]["prune_candidate"])
        self.assertIn(
            "Onboard candidate (passing unreferenced)", by_tag["synth-passing-new:20b"]["advisory"]
        )
        self.assertFalse(by_tag["synth-heavy-accurate:32b"]["prune_candidate"])
        self.assertIn(
            "Onboard candidate (passing unreferenced)",
            by_tag["synth-heavy-accurate:32b"]["advisory"],
        )
        self.assertFalse(by_tag["synth-heavy-referenced:32b"]["prune_candidate"])
        self.assertIn(
            "Keep (high-accuracy heavy local tag)",
            by_tag["synth-heavy-referenced:32b"]["advisory"],
        )
        self.assertFalse(by_tag["synth-runtime-ref:24b"]["prune_candidate"])
        self.assertEqual(report["prune_candidates"], ["synth-weak-slow:70b"])


class TestOnboardModelCliAndPublicSnapshot(unittest.TestCase):
    """Verify onboard-model dry-run/--apply and CI-safe public_snapshot preservation."""

    def _copy_catalogs_to(self, dest: Path) -> None:
        shutil.copytree(Path("catalogs"), dest / "catalogs")

    def test_onboard_model_dry_run_and_apply_pass_schema_and_normalization_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            self._copy_catalogs_to(ws)
            buf_dry = io.StringIO()
            with redirect_stdout(buf_dry):
                rc_dry = run_unified_cli(
                    [
                        "onboard-model",
                        "--provider",
                        "ollama",
                        "--upstream-model",
                        "synth-coder:24b",
                        "--slot-id",
                        "local_synth_coder_24b",
                        "--workspace",
                        str(ws),
                        "--json",
                    ]
                )
            self.assertEqual(rc_dry, 0)
            dry_payload = json.loads(buf_dry.getvalue())
            self.assertEqual(dry_payload["status"], "dry_run")
            self.assertFalse(dry_payload["catalogs_mutated"])
            self.assertEqual(dry_payload["slot_id"], "local_synth_coder_24b")
            self.assertEqual(dry_payload["written_files"], [])

            buf_apply = io.StringIO()
            with redirect_stdout(buf_apply):
                rc_apply = run_unified_cli(
                    [
                        "onboard-model",
                        "--provider",
                        "ollama",
                        "--upstream-model",
                        "synth-coder:24b",
                        "--slot-id",
                        "local_synth_coder_24b",
                        "--workspace",
                        str(ws),
                        "--apply",
                        "--json",
                    ]
                )
            self.assertEqual(rc_apply, 0)
            apply_payload = json.loads(buf_apply.getvalue())
            self.assertEqual(apply_payload["status"], "applied")
            self.assertTrue(apply_payload["catalogs_mutated"])
            self.assertEqual(len(apply_payload["written_files"]), 3)
            self.assertEqual(validate_catalog_normalization(ws), [])
            self.assertEqual(model_activation_check(ws), [])
            for rel in apply_payload["written_files"]:
                doc = json.loads((ws / rel).read_text(encoding="utf-8"))
                if "models/" in rel or rel.endswith("models.json"):
                    schema_name = "models.json"
                elif "model_capabilities/" in rel:
                    schema_name = "model_capabilities.json"
                elif "onboarding_profiles/" in rel:
                    schema_name = "onboarding_profiles.json"
                else:
                    schema_name = Path(rel).name
                self.assertEqual(
                    validate_payload(doc, load_schema(ws / "catalogs" / "schemas" / schema_name)),
                    [],
                )

    def test_public_snapshot_preserves_prior_eval_summary_when_warehouse_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_path = root / "docs" / "public_snapshot.json"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            prior_eval = {
                "api_spend_usd": 0.0,
                "audit_verdict_compliance_rate": 0.88,
                "catalogs_mutated": False,
                "cloud_pass_rate": 0.8,
                "http_429_count": 3,
                "local_pass_rate": 0.85,
                "median_latency_ms": 4500.0,
                "top_skill_lift_highlights": [],
                "verified_runs_total": 420,
                "verifier_bias_findings": [],
                "verifier_bias_status": "calibrated",
            }
            out_path.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0.0",
                        "release_tag": "v0.1.0",
                        "ci_surface": {"coverage_pct": 88.5},
                        "verified_eval_summary": prior_eval,
                    }
                ),
                encoding="utf-8",
            )
            res = export_public_snapshot(
                output_path=out_path,
                workspace_root=Path("."),
                ledger_dir=root / "empty_ledger",
                commit_sha="synth01",
                preserve_eval_summary_if_empty=True,
            )
            self.assertTrue(res["eval_summary_preserved"])
            self.assertFalse(res["catalogs_mutated"])
            written = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(written["verified_eval_summary"]["verified_runs_total"], 420)
            self.assertEqual(written["verified_eval_summary"]["cloud_pass_rate"], 0.8)
            self.assertEqual(written["ci_surface"]["coverage_pct"], 88.5)
            self.assertEqual(written["release_tag"], "v0.1.0")


if __name__ == "__main__":
    unittest.main()
