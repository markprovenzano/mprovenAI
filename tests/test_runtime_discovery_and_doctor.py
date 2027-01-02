"""Synthetic unit tests for runtime discovery, live usage snapshots, and ``--doctor`` CLI."""

from __future__ import annotations

import io
import json
import unittest
from collections.abc import Mapping
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

import adapters
from adapters import (
    BitwardenCommandResult,
    BitwardenSecretResolver,
    EnvSecretResolver,
    HttpTransportResponse,
    OsKeyringSecretResolver,
    SecretResolverRegistry,
    build_live_usage_snapshot,
    discover_local_runtime_models,
    run_drafter_checker_gate_loop,
    run_runtime_doctor,
)
from adapters import onboarding as onboarding_mod
from adapters import onboarding_parts as onboarding_parts_mod
from adapters.model_check import main as model_check_cli_main

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    module_boundary_check,
    static_security_scan,
)
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.routing import resolve_router_entry, select_route
from mprovenAI.harness.runtime_policy import scan_payload_sensitive_data
from mprovenAI.harness.validate import load_schema, validate_payload

USAGE_SNAPSHOT_SCHEMA_PATH = Path("catalogs/schemas/usage_snapshot.json")
ROUTERS_CATALOG_PATH = Path("catalogs/routers.json")
SECRETS_CATALOG_PATH = Path("catalogs/secrets.json")
ONBOARDING_PROFILES_PATH = Path("catalogs/onboarding_profiles.json")


def _synthetic_models_catalog() -> dict[str, Any]:
    """Build a minimal synthetic models catalog with local and cloud slots."""
    return {
        "models": [
            {
                "model_id": "synth_local_ollama",
                "provider": "local_gpu",
                "adapter_type": "ollama",
                "endpoint_url": "http://localhost:19434/v1",
                "upstream_model": "synth-local:8b",
                "api_path": "/v1/chat/completions",
                "health_paths": ["/v1/models", "/api/tags"],
                "auth_header": None,
                "auth_scheme": None,
                "fallback_chain": ["synth_cloud_fast"],
                "context_window": 32768,
                "max_input_tokens": 28672,
                "max_output_tokens": 4096,
                "context_tier": "medium",
                "supports_structured_outputs": True,
                "supports_tool_calling": True,
                "supports_vision": False,
                "supports_streaming": True,
                "supports_prompt_caching": True,
                "reasoning_effort": "none",
                "cost_per_1m_input": 0.0,
                "cost_per_1m_output": 0.0,
                "cost_per_1m_cached_input": 0.0,
                "latency_p95_ms": 1200,
                "tier": "local",
                "privacy_tier": "local_only",
                "rl_prior_weight": 0.5,
                "rpm_limit": 0,
                "tpm_limit": 0,
                "temperature": 0.0,
                "top_p": 1.0,
                "stop_sequences": [],
                "timeout_seconds": 60,
                "capabilities": ["code_generation", "json_schema_strict", "compact_handoff"],
                "quota_policy": {
                    "daily_token_limit": 0,
                    "monthly_budget_usd": 0.0,
                    "daily_request_limit": 0,
                    "quota_source": "local_tracker",
                },
                "eval_priors": {
                    "schema_adherence_rate": 0.9,
                    "gate_pass_rate": 0.85,
                    "sample_count": 0,
                    "last_evaluated_at": None,
                },
                "allowed_harness_types": ["dev", "prod", "review"],
                "secret_ref": None,
                "delegation_tier": "routine_local",
                "schema_maturity": "provisional",
                "status": "planned",
                "description": "Synthetic local Ollama test slot.",
            },
            {
                "model_id": "synth_cloud_fast",
                "provider": "synthetic_cloud",
                "adapter_type": "openai_compatible",
                "endpoint_url": "https://api.synthetic.example/v1",
                "upstream_model": "synth-fast-70b",
                "api_path": "/chat/completions",
                "health_paths": ["/models"],
                "auth_header": "Authorization",
                "auth_scheme": "Bearer",
                "fallback_chain": [],
                "context_window": 128000,
                "max_input_tokens": 119808,
                "max_output_tokens": 8192,
                "context_tier": "large",
                "supports_structured_outputs": True,
                "supports_tool_calling": True,
                "supports_vision": False,
                "supports_streaming": True,
                "supports_prompt_caching": True,
                "reasoning_effort": "low",
                "cost_per_1m_input": 0.0,
                "cost_per_1m_output": 0.0,
                "cost_per_1m_cached_input": 0.0,
                "latency_p95_ms": 900,
                "tier": "fast",
                "privacy_tier": "cloud_zero_retention",
                "rl_prior_weight": 0.6,
                "rpm_limit": 60,
                "tpm_limit": 250000,
                "temperature": 0.0,
                "top_p": 1.0,
                "stop_sequences": [],
                "timeout_seconds": 60,
                "capabilities": ["code_generation", "json_schema_strict", "compact_handoff"],
                "quota_policy": {
                    "daily_token_limit": 2000000,
                    "monthly_budget_usd": 25.0,
                    "daily_request_limit": 1000,
                    "quota_source": "provider_header",
                },
                "eval_priors": {
                    "schema_adherence_rate": 0.94,
                    "gate_pass_rate": 0.9,
                    "sample_count": 0,
                    "last_evaluated_at": None,
                },
                "allowed_harness_types": ["dev", "prod", "review"],
                "secret_ref": "secret://local_env/workspace/synth_cloud_key",
                "delegation_tier": "routine_local",
                "schema_maturity": "provisional",
                "status": "planned",
                "description": "Synthetic cloud fast slot.",
            },
            {
                "model_id": "synth_cloud_unconfigured",
                "provider": "synthetic_cloud",
                "adapter_type": "openai_compatible",
                "endpoint_url": "https://api.other.example/v1",
                "upstream_model": "synth-other",
                "api_path": "/chat/completions",
                "health_paths": ["/models"],
                "auth_header": "Authorization",
                "auth_scheme": "Bearer",
                "fallback_chain": [],
                "context_window": 128000,
                "max_input_tokens": 119808,
                "max_output_tokens": 8192,
                "context_tier": "large",
                "supports_structured_outputs": True,
                "supports_tool_calling": True,
                "supports_vision": False,
                "supports_streaming": True,
                "supports_prompt_caching": True,
                "reasoning_effort": "medium",
                "cost_per_1m_input": 0.0,
                "cost_per_1m_output": 0.0,
                "cost_per_1m_cached_input": 0.0,
                "latency_p95_ms": 1500,
                "tier": "balanced",
                "privacy_tier": "cloud_zero_retention",
                "rl_prior_weight": 0.55,
                "rpm_limit": 40,
                "tpm_limit": 200000,
                "temperature": 0.0,
                "top_p": 1.0,
                "stop_sequences": [],
                "timeout_seconds": 60,
                "capabilities": ["code_generation", "json_schema_strict"],
                "quota_policy": {
                    "daily_token_limit": 1000000,
                    "monthly_budget_usd": 25.0,
                    "daily_request_limit": 500,
                    "quota_source": "provider_header",
                },
                "eval_priors": {
                    "schema_adherence_rate": 0.92,
                    "gate_pass_rate": 0.88,
                    "sample_count": 0,
                    "last_evaluated_at": None,
                },
                "allowed_harness_types": ["dev", "prod", "review"],
                "secret_ref": "secret://local_env/workspace/missing_key",
                "delegation_tier": "standard_balanced",
                "schema_maturity": "provisional",
                "status": "planned",
                "description": "Synthetic cloud slot lacking configured credentials.",
            },
        ]
    }


def _offline_probe(_url: str, _headers: Mapping[str, str], _timeout: int) -> HttpTransportResponse:
    raise OSError("connection refused: local runtime absent")


def _build_test_registry(
    secrets_catalog: Mapping[str, Any],
    *,
    keyring_store: Mapping[tuple[str, str], str] | None = None,
    env_store: Mapping[str, str] | None = None,
    bw_unlocked: bool = False,
) -> SecretResolverRegistry:
    """Build a deterministic multi-backend registry with zero host CLI or keychain side effects."""
    kr_map = dict(keyring_store or {})
    env_map = dict(env_store or {})
    bw_res = BitwardenSecretResolver(
        command_runner=lambda _args: BitwardenCommandResult(
            returncode=0 if bw_unlocked else 127,
            stdout='{"status":"unlocked"}' if bw_unlocked else "",
            stderr="" if bw_unlocked else "bw cli absent",
        )
    )
    kr_res = OsKeyringSecretResolver(
        keyring_getter=lambda svc, acct: kr_map.get((svc, acct)),
    )
    env_res = EnvSecretResolver(env_getter=env_map.get)
    return SecretResolverRegistry([bw_res, kr_res, env_res], secrets_catalog=secrets_catalog)


class RuntimeDiscoveryAndDoctorTests(unittest.TestCase):
    """Verify catalog-driven runtime discovery, usage snapshot bridge, redaction, and --doctor."""

    def setUp(self) -> None:
        secrets_payload, secrets_err = load_catalog_payload(SECRETS_CATALOG_PATH)
        routers_payload, routers_err = load_catalog_payload(ROUTERS_CATALOG_PATH)
        profiles_payload, profiles_err = load_catalog_payload(ONBOARDING_PROFILES_PATH)
        self.assertIsNone(secrets_err)
        self.assertIsNone(routers_err)
        self.assertIsNone(profiles_err)
        assert isinstance(secrets_payload, Mapping)
        assert isinstance(routers_payload, Mapping)
        assert isinstance(profiles_payload, Mapping)
        self.secrets_catalog = secrets_payload
        self.routers_catalog = routers_payload
        self.onboarding_profiles = profiles_payload
        self.usage_schema = load_schema(USAGE_SNAPSHOT_SCHEMA_PATH)

    def test_public_reexports_present_across_adapter_facades(self) -> None:
        """Public discovery helpers stay re-exported across adapters and onboarding facades."""
        for name in (
            "discover_local_runtime_models",
            "build_live_usage_snapshot",
            "run_runtime_doctor",
        ):
            self.assertTrue(hasattr(adapters, name), name)
            self.assertTrue(hasattr(onboarding_mod, name), name)
            self.assertTrue(hasattr(onboarding_parts_mod, name), name)

    def test_discover_local_runtime_models_parses_v1_models_and_honors_ollama_host_and_ipv4(
        self,
    ) -> None:
        """Reachable local runtime returns /v1/models tags, OLLAMA_HOST, and 127.0.0.1 fallback."""
        models_cat = _synthetic_models_catalog()
        seen_urls: list[str] = []

        def fake_probe(
            url: str, _headers: Mapping[str, str], _timeout: int
        ) -> HttpTransportResponse:
            seen_urls.append(url)
            if "127.0.0.1:19434/v1/models" in url:
                body = json.dumps({"data": [{"id": "synth-local:8b"}, {"id": "synth-coder:14b"}]})
                return HttpTransportResponse(status_code=200, body=body, headers={}, latency_ms=12)
            raise OSError("localhost ipv6 refused")

        result = discover_local_runtime_models(
            models_cat,
            onboarding_profiles={"profiles": []},
            probe_transport=fake_probe,
            env_getter=lambda _key: None,
        )
        self.assertTrue(result["any_reachable"])
        self.assertEqual(result["reachable_slot_ids"], ["synth_local_ollama"])
        self.assertEqual(result["discovered_models"], ["synth-local:8b", "synth-coder:14b"])
        self.assertTrue(any("localhost:19434/v1/models" in u for u in seen_urls))
        self.assertTrue(any("127.0.0.1:19434/v1/models" in u for u in seen_urls))
        self.assertEqual(result["runtimes"][0]["endpoint_url"], "http://127.0.0.1:19434/v1")
        self.assertTrue(result["next_steps"])

        # Verify OLLAMA_HOST environment variable takes precedence and normalizes 0.0.0.0.
        host_urls: list[str] = []

        def host_probe(
            url: str, _headers: Mapping[str, str], _timeout: int
        ) -> HttpTransportResponse:
            host_urls.append(url)
            body = json.dumps({"data": [{"id": "env-tag:7b"}]})
            return HttpTransportResponse(status_code=200, body=body, headers={}, latency_ms=9)

        env_result = discover_local_runtime_models(
            models_cat,
            onboarding_profiles={"profiles": []},
            probe_transport=host_probe,
            env_getter=lambda k: "0.0.0.0:19500" if k == "OLLAMA_HOST" else None,
        )
        self.assertEqual(env_result["ollama_host_env"], "http://127.0.0.1:19500")
        self.assertEqual(env_result["discovered_models"], ["env-tag:7b"])
        self.assertTrue(host_urls[0].startswith("http://127.0.0.1:19500/v1/models"))

    def test_absent_local_runtime_routes_cloud_first_via_usage_snapshot_and_gate_loop(
        self,
    ) -> None:
        """Absent local runtime + configured cloud secret builds valid snapshot and routes cloud."""
        models_cat = _synthetic_models_catalog()
        fake_key = "sk-synthetic-demo-token-9999999999999999"
        registry = _build_test_registry(
            self.secrets_catalog,
            env_store={"MPROVENAI_SECRET_WORKSPACE_SYNTH_CLOUD_KEY": fake_key},
        )
        snapshot = build_live_usage_snapshot(
            models_cat,
            secrets_catalog=self.secrets_catalog,
            onboarding_profiles=self.onboarding_profiles,
            probe_transport=_offline_probe,
            secret_resolver=registry,
            now_utc="2026-12-13T18:00:00Z",
        )
        self.assertEqual(validate_payload(snapshot, self.usage_schema), [])
        by_id = {entry["model_id"]: entry["health_status"] for entry in snapshot["models"]}
        self.assertEqual(by_id["synth_local_ollama"], "unavailable")
        self.assertEqual(by_id["synth_cloud_fast"], "healthy")
        self.assertEqual(by_id["synth_cloud_unconfigured"], "unavailable")

        # Verify select_route chooses the ready cloud slot automatically.
        router, err = resolve_router_entry(self.routers_catalog["routers"], None)
        self.assertIsNone(err)
        assert router is not None
        decision = select_route(
            models=models_cat["models"],
            router=router,
            goal={"complexity": "standard", "delegation_tier": "routine_local"},
            usage_snapshot=snapshot,
            allowed_model_statuses=("active", "planned"),
            run_shadow=False,
        )
        self.assertEqual(decision["selected_model_id"], "synth_cloud_fast")

        # Verify run_drafter_checker_gate_loop routes automatically to the ready cloud slot.
        responses = iter(
            [
                HttpTransportResponse(
                    status_code=200,
                    body=json.dumps(
                        {
                            "choices": [
                                {
                                    "message": {
                                        "content": (
                                            "Deterministic gates validate every step cleanly."
                                        )
                                    }
                                }
                            ],
                            "usage": {"prompt_tokens": 18, "completion_tokens": 10},
                        }
                    ),
                    headers={},
                    latency_ms=42,
                ),
                HttpTransportResponse(
                    status_code=200,
                    body=json.dumps(
                        {
                            "choices": [
                                {
                                    "message": {
                                        "content": (
                                            "Verified aligned with zero mismatches detected."
                                        )
                                    }
                                }
                            ],
                            "usage": {"prompt_tokens": 24, "completion_tokens": 9},
                        }
                    ),
                    headers={},
                    latency_ms=35,
                ),
            ]
        )
        synthetic_caps = {
            "model_capabilities": [
                {
                    "model_id": "synth_local_ollama",
                    "runtime_class": "local_ollama",
                    "provider_family": "ollama",
                    "workflow_roles": ["drafter", "mismatch_checker"],
                    "strengths": ["private_local"],
                    "speed_tier": "fast",
                    "cost_profile": "zero_local",
                },
                {
                    "model_id": "synth_cloud_fast",
                    "runtime_class": "cloud_openai_compatible",
                    "provider_family": "synthetic_cloud",
                    "workflow_roles": ["drafter", "mismatch_checker"],
                    "strengths": ["low_latency"],
                    "speed_tier": "ultra_fast",
                    "cost_profile": "free_tier_or_low_cost",
                },
                {
                    "model_id": "synth_cloud_unconfigured",
                    "runtime_class": "cloud_openai_compatible",
                    "provider_family": "synthetic_cloud",
                    "workflow_roles": ["drafter", "mismatch_checker"],
                    "strengths": ["structured_json"],
                    "speed_tier": "balanced",
                    "cost_profile": "standard_cloud",
                },
            ]
        }
        loop_report = run_drafter_checker_gate_loop(
            "Summarize the deterministic gate contract affirmatively.",
            "Deterministic gates run ahead of state commits.",
            goal={"complexity": "standard", "delegation_tier": "routine_local"},
            usage_snapshot=snapshot,
            models_catalog=models_cat,
            routers_catalog=self.routers_catalog,
            secrets_catalog=self.secrets_catalog,
            model_capabilities=synthetic_caps,
            onboarding_profiles={"profiles": []},
            secret_resolver=registry,
            prefer_distinct_checker=False,
            allow_same_family=True,
            http_transport=lambda _u, _h, _b, _t: next(responses),
        )
        self.assertEqual(loop_report["status"], "ok")
        self.assertEqual(loop_report["drafter"]["model_id"], "synth_cloud_fast")
        self.assertEqual(loop_report["mismatch_checker"]["model_id"], "synth_cloud_fast")
        self.assertFalse(loop_report["catalogs_mutated"])

    def test_doctor_uses_catalog_preference_rank_supports_override_and_redacts_secrets(
        self,
    ) -> None:
        """Doctor derives default from preference_rank, honors override, and redacts raw keys."""
        models_cat = _synthetic_models_catalog()
        raw_secret = "gsk_super_secret_synthetic_credential_abcdef1234567890"
        registry = _build_test_registry(
            self.secrets_catalog,
            keyring_store={("mprovenAI:workspace", "synth_cloud_key"): raw_secret},
        )

        def leaky_error_probe(
            _url: str, _headers: Mapping[str, str], _timeout: int
        ) -> HttpTransportResponse:
            raise OSError(f"connection refused with Bearer {raw_secret}")

        report = run_runtime_doctor(
            models_cat,
            secrets_catalog=self.secrets_catalog,
            onboarding_profiles=self.onboarding_profiles,
            probe_transport=leaky_error_probe,
            secret_resolver=registry,
            now_utc="2026-12-13T18:05:00Z",
        )
        self.assertEqual(report["status"], "ready_cloud_only")
        self.assertTrue(report["ready"])
        self.assertEqual(report["ready_slots"], ["synth_cloud_fast"])
        self.assertEqual(report["default_secret_backend"], "bitwarden")
        self.assertFalse(report["catalogs_mutated"])

        backends = {b["adapter_id"]: b for b in report["secret_backends"]}
        self.assertTrue(backends["bitwarden"]["recommended_default"])
        self.assertFalse(backends["os_keyring"]["recommended_default"])
        self.assertIn("os_keyring", backends)
        self.assertIn("local_env", backends)
        self.assertEqual(report["secret_backends"][0]["adapter_id"], "bitwarden")

        # Verify explicit preferred_secret_backend override promotes os_keyring cleanly.
        override_report = run_runtime_doctor(
            models_cat,
            secrets_catalog=self.secrets_catalog,
            onboarding_profiles=self.onboarding_profiles,
            preferred_secret_backend="os_keyring",
            probe_transport=leaky_error_probe,
            secret_resolver=registry,
            now_utc="2026-12-13T18:05:00Z",
        )
        self.assertEqual(override_report["default_secret_backend"], "os_keyring")
        self.assertEqual(override_report["secret_backends"][0]["adapter_id"], "os_keyring")
        override_backends = {b["adapter_id"]: b for b in override_report["secret_backends"]}
        self.assertTrue(override_backends["os_keyring"]["recommended_default"])
        self.assertFalse(override_backends["bitwarden"]["recommended_default"])

        # Verify unknown or inactive preferred_secret_backend raises ValueError.
        with self.assertRaises(ValueError):
            run_runtime_doctor(
                models_cat,
                secrets_catalog=self.secrets_catalog,
                onboarding_profiles=self.onboarding_profiles,
                preferred_secret_backend="openbao",
                probe_transport=_offline_probe,
                secret_resolver=registry,
            )

        # Validate Draft 2020-12 usage_snapshot schema and strict redaction.
        self.assertEqual(validate_payload(report["usage_snapshot"], self.usage_schema), [])
        serialized = json.dumps(report)
        self.assertNotIn(raw_secret, serialized)
        self.assertEqual(scan_payload_sensitive_data(report, check_pii=True), [])

        # Confirm affirmative positive framing across guidance and next steps.
        prose = " ".join(
            [*report["next_steps"], *(str(b["guidance"]) for b in report["secret_backends"])]
        )
        self.assertEqual(negative_framing_detector(prose), [])
        self.assertEqual(stateful_drift_detector(prose), [])

    def test_cli_doctor_exit_codes_and_json_structure(self) -> None:
        """CLI --doctor exits 0 when any slot is ready and exits 1 with guidance when zero ready."""
        ready_report = {
            "status": "ready_cloud_only",
            "ready": True,
            "ready_slots": ["synth_cloud_fast"],
            "ready_local_slots": [],
            "ready_cloud_slots": ["synth_cloud_fast"],
            "local_runtimes": [{"reachable": False, "installed_models": []}],
            "discovered_local_models": [],
            "default_secret_backend": "os_keyring",
            "secret_backends": [
                {"adapter_id": "os_keyring", "recommended_default": True, "ready": True}
            ],
            "slot_diagnostics": [],
            "usage_snapshot": {
                "snapshot_at_utc": "2026-12-13T18:10:00Z",
                "scope": "workspace",
                "remaining_budget_usd": 25.0,
                "period_budget_usd": 25.0,
                "quota_headroom_ratio": 1.0,
                "models": [{"model_id": "synth_cloud_fast", "health_status": "healthy"}],
                "schema_maturity": "provisional",
            },
            "next_steps": ["Cloud-first ready via synth_cloud_fast."],
            "catalogs_mutated": False,
        }
        buf_ready = io.StringIO()
        with (
            patch("adapters.onboarding.run_runtime_doctor", return_value=ready_report),
            redirect_stdout(buf_ready),
        ):
            rc_ready = model_check_cli_main(["--doctor", "--json"])
        self.assertEqual(rc_ready, 0)
        parsed_ready = json.loads(buf_ready.getvalue())
        self.assertEqual(parsed_ready["status"], "ready_cloud_only")
        self.assertFalse(parsed_ready["catalogs_mutated"])
        self.assertEqual(validate_payload(parsed_ready["usage_snapshot"], self.usage_schema), [])

        empty_report = {
            **ready_report,
            "status": "needs_setup",
            "ready": False,
            "ready_slots": [],
            "ready_cloud_slots": [],
            "next_steps": ["Add key in os_keyring, bitwarden, or local_env, or start local."],
        }
        buf_empty = io.StringIO()
        with (
            patch("adapters.onboarding.run_runtime_doctor", return_value=empty_report),
            redirect_stdout(buf_empty),
        ):
            rc_empty = model_check_cli_main(["--doctor", "--json"])
        self.assertEqual(rc_empty, 1)
        parsed_empty = json.loads(buf_empty.getvalue())
        self.assertEqual(parsed_empty["status"], "needs_setup")
        self.assertTrue(parsed_empty["next_steps"])
        self.assertFalse(parsed_empty["catalogs_mutated"])

    def test_discovery_module_size_complexity_boundaries_and_anti_hardcoding(self) -> None:
        """Discovery and CLI modules obey line caps, McCabe <= 10, purity, and zero hardcoding."""
        discovery_path = Path("adapters/onboarding_parts/discovery.py")
        cli_path = Path("adapters/model_check_parts/cli.py")
        self.assertLessEqual(len(discovery_path.read_text(encoding="utf-8").splitlines()), 400)
        self.assertLessEqual(len(cli_path.read_text(encoding="utf-8").splitlines()), 400)
        self.assertEqual(module_boundary_check(), [])
        self.assertEqual(complexity_cap_check([discovery_path, cli_path], max_complexity=10), [])
        self.assertEqual(static_security_scan([discovery_path, cli_path]), [])

        forbidden_tokens = (
            "_DESKTOP_DEFAULT",
            "local_gpu_default",
            "cloud_groq_fast",
            "cloud_nvidia_nim_default",
            "llama-3.3-70b-versatile",
            "nemotron",
            "api.groq.com",
            "integrate.api.nvidia.com",
            "localhost:11434",
        )
        for mod_path in (discovery_path, cli_path):
            text = mod_path.read_text(encoding="utf-8")
            for token in forbidden_tokens:
                self.assertNotIn(token, text, f"hardcoded token {token!r} in {mod_path}")

    def test_doctor_status_matrix_and_bitwarden_and_env_getter_paths(self) -> None:
        """Doctor reports ready_local_only, ready_local_and_cloud, needs_setup, and bitwarden."""
        models_cat = _synthetic_models_catalog()

        def ok_local_probe(
            _url: str, _headers: Mapping[str, str], _timeout: int
        ) -> HttpTransportResponse:
            return HttpTransportResponse(
                status_code=200,
                body=json.dumps({"data": [{"id": "synth-local:8b"}]}),
                headers={},
                latency_ms=5,
            )

        empty_registry = _build_test_registry(self.secrets_catalog)
        local_only = run_runtime_doctor(
            models_cat,
            secrets_catalog=self.secrets_catalog,
            onboarding_profiles=self.onboarding_profiles,
            probe_transport=ok_local_probe,
            secret_resolver=empty_registry,
            now_utc="2026-12-13T18:15:00Z",
        )
        self.assertEqual(local_only["status"], "ready_local_only")
        self.assertEqual(local_only["ready_local_slots"], ["synth_local_ollama"])
        self.assertEqual(local_only["ready_cloud_slots"], [])
        self.assertEqual(validate_payload(local_only["usage_snapshot"], self.usage_schema), [])

        bw_secret = "bw-synthetic-secret-token-777777777777"
        bw_res = BitwardenSecretResolver(
            command_runner=lambda args: BitwardenCommandResult(
                returncode=0,
                stdout=(
                    '{"status":"unlocked"}'
                    if args[0] == "status"
                    else json.dumps({"login": {"password": bw_secret}})
                ),
                stderr="",
            )
        )
        bw_registry = SecretResolverRegistry(
            [
                bw_res,
                OsKeyringSecretResolver(keyring_getter=lambda _s, _a: None),
                EnvSecretResolver(env_getter=lambda _k: None),
            ],
            secrets_catalog=self.secrets_catalog,
        )
        both = run_runtime_doctor(
            models_cat,
            secrets_catalog=self.secrets_catalog,
            onboarding_profiles=self.onboarding_profiles,
            probe_transport=ok_local_probe,
            secret_resolver=bw_registry,
            now_utc="2026-12-13T18:16:00Z",
        )
        self.assertEqual(both["status"], "ready_local_and_cloud")
        self.assertIn("synth_local_ollama", both["ready_local_slots"])
        self.assertIn("synth_cloud_fast", both["ready_cloud_slots"])
        self.assertNotIn(bw_secret, json.dumps(both))

        needs_setup = run_runtime_doctor(
            models_cat,
            secrets_catalog=self.secrets_catalog,
            onboarding_profiles=self.onboarding_profiles,
            probe_transport=_offline_probe,
            secret_resolver=empty_registry,
            now_utc="2026-12-13T18:17:00Z",
        )
        self.assertEqual(needs_setup["status"], "needs_setup")
        self.assertFalse(needs_setup["ready"])
        self.assertEqual(needs_setup["ready_slots"], [])
        self.assertTrue(needs_setup["next_steps"])

    def test_roadmap_archive_and_onboarding_dependency_update(self) -> None:
        """Roadmap archives #95 cleanly and marks zero-prereq onboarding in_progress."""
        roadmap, rm_err = load_catalog_payload(Path("catalogs/roadmap.json"))
        completed, comp_err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        self.assertIsNone(rm_err)
        self.assertIsNone(comp_err)
        assert isinstance(roadmap, Mapping)
        assert isinstance(completed, Mapping)

        open_by_id = {s["slice_id"]: s for s in roadmap["slices"]}
        done_by_id = {s["slice_id"]: s for s in completed["completed_slices"]}
        self.assertNotIn("shard-oversized-catalogs", open_by_id)
        archived = done_by_id["shard-oversized-catalogs"]
        self.assertEqual(archived["status"], "completed")
        self.assertEqual(archived["pr_ref"], "#95")
        self.assertEqual(archived["merged_commit"], "ab57d5c88f907e377fe799cd94ba39832960c3f1")

        onboarding_slice = done_by_id["zero-prereq-onboarding-and-runtime-discovery"]
        self.assertNotIn("zero-prereq-onboarding-and-runtime-discovery", open_by_id)
        self.assertEqual(onboarding_slice["status"], "completed")
        self.assertEqual(onboarding_slice["pr_ref"], "#97")
        self.assertEqual(
            onboarding_slice["dependencies"],
            ["split-adapter-onboarding", "split-adapter-model-check"],
        )


if __name__ == "__main__":
    unittest.main()
