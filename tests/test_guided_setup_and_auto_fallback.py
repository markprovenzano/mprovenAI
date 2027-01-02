"""Synthetic tests for guided ``--setup``, catalog-ranked backends, and ``--gate-loop`` fallback."""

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
    SecretValue,
    run_drafter_checker_gate_loop,
    run_guided_setup,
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
from mprovenAI.harness.runtime_policy import scan_payload_sensitive_data
from mprovenAI.harness.validate import load_schema, validate_payload

ROADMAP_PATH = Path("catalogs/roadmap.json")
ROADMAP_COMPLETED_PATH = Path("catalogs/roadmap_completed.json")
ROADMAP_SCHEMA_PATH = Path("catalogs/schemas/roadmap.json")
USAGE_SNAPSHOT_SCHEMA_PATH = Path("catalogs/schemas/usage_snapshot.json")
ROUTERS_CATALOG_PATH = Path("catalogs/routers.json")
SECRETS_CATALOG_PATH = Path("catalogs/secrets.json")
ONBOARDING_PROFILES_PATH = Path("catalogs/onboarding_profiles.json")


def _synthetic_models_catalog() -> dict[str, Any]:
    """Build a synthetic models catalog with one offline local slot and two cloud slots."""
    return {
        "models": [
            {
                "model_id": "synth_local_ollama",
                "provider": "local_gpu",
                "adapter_type": "ollama",
                "endpoint_url": "http://localhost:19434/v1",
                "upstream_model": "synth-local:8b",
                "api_path": "/v1/chat/completions",
                "health_paths": ["/v1/models"],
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
                "description": "Synthetic fast cloud test slot.",
            },
            {
                "model_id": "synth_cloud_checker",
                "provider": "synthetic_cloud_b",
                "adapter_type": "openai_compatible",
                "endpoint_url": "https://api.checker.example/v1",
                "upstream_model": "synth-checker-120b",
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
                "latency_p95_ms": 1400,
                "tier": "balanced",
                "privacy_tier": "cloud_zero_retention",
                "rl_prior_weight": 0.58,
                "rpm_limit": 40,
                "tpm_limit": 200000,
                "temperature": 0.0,
                "top_p": 1.0,
                "stop_sequences": [],
                "timeout_seconds": 60,
                "capabilities": ["code_generation", "json_schema_strict", "compact_handoff"],
                "quota_policy": {
                    "daily_token_limit": 1000000,
                    "monthly_budget_usd": 25.0,
                    "daily_request_limit": 500,
                    "quota_source": "provider_header",
                },
                "eval_priors": {
                    "schema_adherence_rate": 0.93,
                    "gate_pass_rate": 0.9,
                    "sample_count": 0,
                    "last_evaluated_at": None,
                },
                "allowed_harness_types": ["dev", "prod", "review"],
                "secret_ref": "secret://local_env/workspace/synth_checker_key",
                "delegation_tier": "standard_balanced",
                "schema_maturity": "provisional",
                "status": "planned",
                "description": "Synthetic secondary cloud slot for distinct mismatch checking.",
            },
        ]
    }


def _synthetic_capabilities() -> dict[str, Any]:
    return {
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
                "model_id": "synth_cloud_checker",
                "runtime_class": "cloud_openai_compatible",
                "provider_family": "synthetic_cloud_b",
                "workflow_roles": ["drafter", "mismatch_checker"],
                "strengths": ["structured_json"],
                "speed_tier": "balanced",
                "cost_profile": "standard_cloud",
            },
        ]
    }


def _offline_probe(_url: str, _headers: Mapping[str, str], _timeout: int) -> HttpTransportResponse:
    raise OSError("connection refused: local runtime offline")


class _StubFutureResolver:
    """Minimal synthetic resolver simulating a future cataloged secret backend."""

    def __init__(self, adapter_id: str, secret_value: str) -> None:
        self._adapter_id = adapter_id
        self._secret_value = secret_value

    @property
    def adapter_id(self) -> str:
        return self._adapter_id

    def supports_environment(self, environment: str) -> bool:
        return environment == "local"

    def resolve(self, secret_ref: str, *, environment: str = "local") -> SecretValue:
        if environment != "local":
            raise PermissionError("unsupported environment")
        return SecretValue(self._secret_value, ref=secret_ref)


class GuidedSetupAndAutoFallbackTests(unittest.TestCase):
    """Verify guided setup across backends, redaction, CLI flags, and --gate-loop fallback."""

    def setUp(self) -> None:
        secrets_payload, s_err = load_catalog_payload(SECRETS_CATALOG_PATH)
        routers_payload, r_err = load_catalog_payload(ROUTERS_CATALOG_PATH)
        profiles_payload, p_err = load_catalog_payload(ONBOARDING_PROFILES_PATH)
        self.assertIsNone(s_err)
        self.assertIsNone(r_err)
        self.assertIsNone(p_err)
        assert isinstance(secrets_payload, Mapping)
        assert isinstance(routers_payload, Mapping)
        assert isinstance(profiles_payload, Mapping)
        self.secrets_catalog = secrets_payload
        self.routers_catalog = routers_payload
        self.onboarding_profiles = profiles_payload
        self.usage_schema = load_schema(USAGE_SNAPSHOT_SCHEMA_PATH)

    def test_public_reexport_of_run_guided_setup(self) -> None:
        """run_guided_setup stays re-exported across adapters and onboarding facades."""
        self.assertTrue(hasattr(adapters, "run_guided_setup"))
        self.assertTrue(hasattr(onboarding_mod, "run_guided_setup"))
        self.assertTrue(hasattr(onboarding_parts_mod, "run_guided_setup"))

    def test_guided_setup_os_keyring_stores_secret_verifies_and_redacts(self) -> None:
        """Guided setup stores into os_keyring via injector, verifies ready, and leaks zero keys."""
        models_cat = _synthetic_models_catalog()
        kr_store: dict[tuple[str, str], str] = {}
        raw_secret = "gsk_wizard_secret_token_9876543210abcdef"
        bw_res = BitwardenSecretResolver(
            command_runner=lambda _args: BitwardenCommandResult(127, "", "bw cli absent")
        )
        kr_res = OsKeyringSecretResolver(keyring_getter=lambda svc, acct: kr_store.get((svc, acct)))
        env_res = EnvSecretResolver(env_getter=lambda _k: None)
        registry = SecretResolverRegistry(
            [bw_res, kr_res, env_res], secrets_catalog=self.secrets_catalog
        )

        answers = iter(["os_keyring", "synth_cloud_fast"])
        buf = io.StringIO()
        with redirect_stdout(buf):
            summary = run_guided_setup(
                models_cat,
                secrets_catalog=self.secrets_catalog,
                onboarding_profiles=self.onboarding_profiles,
                input_fn=lambda _p: next(answers),
                secret_input_fn=lambda _p: raw_secret,
                keyring_setter=lambda svc, acct, val: kr_store.__setitem__((svc, acct), val),
                probe_transport=_offline_probe,
                secret_resolver=registry,
                env_getter=lambda _k: None,
                now_utc="2026-12-13T19:00:00Z",
            )
        stdout_text = buf.getvalue()
        serialized = json.dumps(summary)
        self.assertTrue(summary["ready"])
        self.assertEqual(summary["status"], "ready_cloud_only")
        self.assertEqual(summary["selected_secret_backend"], "os_keyring")
        self.assertEqual(summary["target_slot_id"], "synth_cloud_fast")
        self.assertEqual(
            summary["target_secret_ref"], "secret://os_keyring/workspace/synth_cloud_key"
        )
        self.assertTrue(summary["credential_stored"])
        self.assertEqual(kr_store[("mprovenAI:workspace", "synth_cloud_key")], raw_secret)
        self.assertTrue(summary["secret_verification"]["ready"])
        self.assertTrue(summary["secret_verification"]["resolved"])
        self.assertFalse(summary["catalogs_mutated"])
        self.assertEqual(validate_payload(summary["usage_snapshot"], self.usage_schema), [])
        self.assertNotIn(raw_secret, serialized)
        self.assertNotIn(raw_secret, stdout_text)
        self.assertEqual(scan_payload_sensitive_data(summary, check_pii=True), [])
        self.assertEqual(negative_framing_detector(stdout_text), [])
        self.assertEqual(stateful_drift_detector(stdout_text), [])

    def test_guided_setup_bitwarden_and_local_env_and_future_backend(self) -> None:
        """Guided setup handles bitwarden, local_env, and any future cataloged active backend."""
        models_cat = _synthetic_models_catalog()
        bw_secret = "sk-bw-wizard-secret-1111222233334444"
        env_secret = "sk-env-wizard-secret-5555666677778888"

        bw_res = BitwardenSecretResolver(
            command_runner=lambda args: BitwardenCommandResult(
                returncode=0,
                stdout=(
                    '{"status":"unlocked"}'
                    if args[0] == "status"
                    else json.dumps({"login": {"password": bw_secret}})
                ),
                stderr="",
            ),
            session_getter=lambda k: "session-token-present" if k == "BW_SESSION" else None,
        )
        kr_res = OsKeyringSecretResolver(keyring_getter=lambda _s, _a: None)
        env_store = {"MPROVENAI_SECRET_WORKSPACE_SYNTH_CLOUD_KEY": env_secret}
        env_res = EnvSecretResolver(env_getter=env_store.get)
        registry = SecretResolverRegistry(
            [bw_res, kr_res, env_res], secrets_catalog=self.secrets_catalog
        )

        # 1. Bitwarden (rank 1 default when Enter pressed on both prompts).
        bw_lines: list[str] = []
        bw_answers = iter(["", "synth_cloud_fast"])
        bw_summary = run_guided_setup(
            models_cat,
            secrets_catalog=self.secrets_catalog,
            onboarding_profiles=self.onboarding_profiles,
            input_fn=lambda _p: next(bw_answers),
            probe_transport=_offline_probe,
            secret_resolver=registry,
            env_getter=lambda k: "active-bw-session" if k == "BW_SESSION" else None,
            output_fn=bw_lines.append,
            now_utc="2026-12-13T19:05:00Z",
        )
        self.assertEqual(bw_summary["selected_secret_backend"], "bitwarden")
        self.assertEqual(bw_summary["backend_setup"]["backend_mode"], "password_manager")
        self.assertEqual(
            bw_summary["backend_setup"]["expected_item_name"],
            "mprovenAI/workspace/synth_cloud_key",
        )
        self.assertTrue(bw_summary["backend_setup"]["bw_session_set"])
        self.assertTrue(bw_summary["ready"])
        self.assertFalse(bw_summary["catalogs_mutated"])
        self.assertNotIn(bw_secret, json.dumps(bw_summary))
        self.assertNotIn(bw_secret, "\n".join(bw_lines))

        # 2. Ephemeral local_env via preferred_secret_backend override.
        env_lines: list[str] = []
        env_answers = iter(["", "synth_cloud_fast"])
        env_summary = run_guided_setup(
            models_cat,
            secrets_catalog=self.secrets_catalog,
            onboarding_profiles=self.onboarding_profiles,
            preferred_secret_backend="local_env",
            input_fn=lambda _p: next(env_answers),
            probe_transport=_offline_probe,
            secret_resolver=registry,
            env_getter=env_store.get,
            output_fn=env_lines.append,
            now_utc="2026-12-13T19:06:00Z",
        )
        self.assertEqual(env_summary["selected_secret_backend"], "local_env")
        self.assertEqual(env_summary["backend_setup"]["backend_mode"], "process_env_ephemeral")
        self.assertEqual(
            env_summary["backend_setup"]["expected_env_var"],
            "MPROVENAI_SECRET_WORKSPACE_SYNTH_CLOUD_KEY",
        )
        self.assertTrue(env_summary["backend_setup"]["env_var_present"])
        self.assertIn("powershell", env_summary["backend_setup"]["export_hints"])
        self.assertIn("posix", env_summary["backend_setup"]["export_hints"])
        self.assertFalse(env_summary["catalogs_mutated"])
        self.assertNotIn(env_secret, json.dumps(env_summary))
        self.assertNotIn(env_secret, "\n".join(env_lines))

        # 3. Future cataloged backend ranked 1 in a synthetic secrets catalog.
        future_secret = "sk-future-kms-credential-0000999988887777"
        future_secrets_cat = {
            "adapters": [
                {
                    "id": "future_kms",
                    "adapter_type": "vault_api",
                    "supports_rotation": True,
                    "tenant_scope": "workspace",
                    "ref_scheme": "secret://",
                    "allowed_environments": ["local"],
                    "preference_rank": 1,
                    "recommended_tier": "preferred",
                    "recommended_use_case": "Future active workspace KMS backend.",
                    "schema_maturity": "stable",
                    "status": "active",
                    "description": "Future cataloged KMS adapter.",
                }
            ]
        }
        future_profiles = {
            "profiles": [
                {
                    "profile_id": "secrets:future_kms",
                    "entity_catalog": "secrets.json",
                    "entity_id": "future_kms",
                    "entity_kind": "secret_adapter",
                    "ref_template": "secret://future_kms/<scope>/<key_name>",
                    "storage_boundary": "external_vault",
                    "setup_steps": ["Authenticate with future_kms CLI outside Git."],
                    "verification_command_hint": "future-kms status",
                    "supports_guided_setup": True,
                    "schema_maturity": "stable",
                    "status": "active",
                }
            ]
        }
        future_reg = SecretResolverRegistry(
            [_StubFutureResolver("future_kms", future_secret)],
            secrets_catalog=future_secrets_cat,
        )
        future_doc = run_runtime_doctor(
            models_cat,
            secrets_catalog=future_secrets_cat,
            onboarding_profiles=future_profiles,
            probe_transport=_offline_probe,
            secret_resolver=future_reg,
        )
        self.assertEqual(future_doc["default_secret_backend"], "future_kms")

        future_lines: list[str] = []
        future_answers = iter(["", "synth_cloud_fast"])
        future_setup = run_guided_setup(
            models_cat,
            secrets_catalog=future_secrets_cat,
            onboarding_profiles=future_profiles,
            input_fn=lambda _p: next(future_answers),
            probe_transport=_offline_probe,
            secret_resolver=future_reg,
            output_fn=future_lines.append,
        )
        self.assertEqual(future_setup["selected_secret_backend"], "future_kms")
        self.assertEqual(future_setup["backend_setup"]["backend_mode"], "external_vault")
        self.assertTrue(future_setup["ready"])
        self.assertFalse(future_setup["catalogs_mutated"])
        self.assertNotIn(future_secret, json.dumps(future_setup))
        self.assertNotIn(future_secret, "\n".join(future_lines))

    def test_gate_loop_auto_probe_and_probe_first_route_cloud_first_when_local_offline(
        self,
    ) -> None:
        """--gate-loop auto-probe marks offline local slots unavailable and routes to cloud."""
        models_cat = _synthetic_models_catalog()
        caps = _synthetic_capabilities()
        raw_secret = "gsk_auto_fallback_secret_token_1234567890"
        kr_store = {("mprovenAI:workspace", "synth_cloud_key"): raw_secret}
        bw_res = BitwardenSecretResolver(
            command_runner=lambda _a: BitwardenCommandResult(127, "", "bw cli absent")
        )
        kr_res = OsKeyringSecretResolver(keyring_getter=lambda svc, acct: kr_store.get((svc, acct)))
        env_res = EnvSecretResolver(env_getter=lambda _k: None)
        registry = SecretResolverRegistry(
            [bw_res, kr_res, env_res], secrets_catalog=self.secrets_catalog
        )

        def make_responses() -> Any:
            return iter(
                [
                    HttpTransportResponse(
                        status_code=200,
                        body=json.dumps(
                            {
                                "choices": [
                                    {
                                        "message": {
                                            "content": (
                                                "Catalog-driven routing runs reliably in cloud."
                                            )
                                        }
                                    }
                                ],
                                "usage": {"prompt_tokens": 16, "completion_tokens": 9},
                            }
                        ),
                        headers={},
                        latency_ms=30,
                    ),
                    HttpTransportResponse(
                        status_code=200,
                        body=json.dumps(
                            {
                                "choices": [
                                    {
                                        "message": {
                                            "content": "Verified aligned with zero mismatches."
                                        }
                                    }
                                ],
                                "usage": {"prompt_tokens": 22, "completion_tokens": 8},
                            }
                        ),
                        headers={},
                        latency_ms=25,
                    ),
                ]
            )

        # 1. Explicit auto_probe=True with single ready cloud slot in os_keyring.
        res_iter = make_responses()
        auto_report = run_drafter_checker_gate_loop(
            "Summarize catalog-driven cloud fallback affirmatively.",
            "Offline local runtimes route to ready cloud slots.",
            goal={"complexity": "standard", "delegation_tier": "routine_local"},
            models_catalog=models_cat,
            routers_catalog=self.routers_catalog,
            secrets_catalog=self.secrets_catalog,
            model_capabilities=caps,
            onboarding_profiles=self.onboarding_profiles,
            secret_resolver=registry,
            auto_probe=True,
            preferred_secret_backend="os_keyring",
            allow_same_family=True,
            probe_transport=_offline_probe,
            http_transport=lambda _u, _h, _b, _t: next(res_iter),
        )
        self.assertEqual(auto_report["status"], "ok")
        self.assertTrue(auto_report["routing"]["usage_snapshot_auto_probed"])
        self.assertEqual(auto_report["drafter"]["model_id"], "synth_cloud_fast")
        self.assertEqual(auto_report["mismatch_checker"]["model_id"], "synth_cloud_fast")
        snap_by_id = {
            m["model_id"]: m["health_status"] for m in auto_report["usage_snapshot"]["models"]
        }
        self.assertEqual(snap_by_id["synth_local_ollama"], "unavailable")
        self.assertEqual(snap_by_id["synth_cloud_fast"], "healthy")
        self.assertNotIn(raw_secret, json.dumps(auto_report))
        self.assertFalse(auto_report["catalogs_mutated"])

        # 2. Automatic probe_first=True with both slots omitted and two ready cloud slots.
        kr_store[("mprovenAI:workspace", "synth_checker_key")] = "gsk_checker_secret_222233334444"
        res_iter_2 = make_responses()

        def cloud_probe(
            url: str, _headers: Mapping[str, str], _timeout: int
        ) -> HttpTransportResponse:
            if "localhost" in url or "127.0.0.1" in url:
                raise OSError("local runtime offline")
            return HttpTransportResponse(200, '{"data":[]}', {}, 8)

        probe_first_report = run_drafter_checker_gate_loop(
            "Summarize distinct cloud drafter and checker fallback.",
            "Two cloud slots stay ready while local runtimes stay offline.",
            goal={"complexity": "standard", "delegation_tier": "routine_local"},
            models_catalog=models_cat,
            routers_catalog=self.routers_catalog,
            secrets_catalog=self.secrets_catalog,
            model_capabilities=caps,
            onboarding_profiles=self.onboarding_profiles,
            secret_resolver=registry,
            probe_first=True,
            preferred_secret_backend="os_keyring",
            probe_transport=cloud_probe,
            http_transport=lambda _u, _h, _b, _t: next(res_iter_2),
        )
        self.assertEqual(probe_first_report["status"], "ok")
        self.assertTrue(probe_first_report["routing"]["usage_snapshot_auto_probed"])
        self.assertEqual(probe_first_report["drafter"]["model_id"], "synth_cloud_fast")
        self.assertEqual(probe_first_report["mismatch_checker"]["model_id"], "synth_cloud_checker")

    def test_cli_setup_doctor_secret_backend_and_gate_loop_auto_probe_flags(self) -> None:
        """CLI forwards --secret-backend to --doctor/--setup and --auto-probe to --gate-loop."""
        captured_doctor: dict[str, Any] = {}
        captured_setup: dict[str, Any] = {}
        captured_gate: dict[str, Any] = {}

        def fake_doctor(*_args: Any, **kwargs: Any) -> dict[str, Any]:
            captured_doctor.update(kwargs)
            return {
                "status": "ready_cloud_only",
                "ready": True,
                "ready_slots": ["synth_cloud_fast"],
                "default_secret_backend": kwargs.get("preferred_secret_backend"),
                "catalogs_mutated": False,
            }

        def fake_setup(*_args: Any, **kwargs: Any) -> dict[str, Any]:
            captured_setup.update(kwargs)
            return {
                "status": "ready_cloud_only",
                "ready": True,
                "selected_secret_backend": kwargs.get("preferred_secret_backend") or "bitwarden",
                "catalogs_mutated": False,
            }

        def fake_gate(*_args: Any, **kwargs: Any) -> dict[str, Any]:
            captured_gate.update(kwargs)
            return {"status": "ok", "catalogs_mutated": False}

        buf_doc = io.StringIO()
        with (
            patch("adapters.onboarding.run_runtime_doctor", side_effect=fake_doctor),
            redirect_stdout(buf_doc),
        ):
            rc_doc = model_check_cli_main(["--doctor", "--json", "--secret-backend", "os_keyring"])
        self.assertEqual(rc_doc, 0)
        self.assertEqual(captured_doctor["preferred_secret_backend"], "os_keyring")
        self.assertEqual(json.loads(buf_doc.getvalue())["default_secret_backend"], "os_keyring")

        buf_setup = io.StringIO()
        with (
            patch("adapters.onboarding.run_guided_setup", side_effect=fake_setup),
            redirect_stdout(buf_setup),
        ):
            rc_setup = model_check_cli_main(["--setup", "--secret-backend", "local_env"])
        self.assertEqual(rc_setup, 0)
        self.assertEqual(captured_setup["preferred_secret_backend"], "local_env")
        self.assertEqual(json.loads(buf_setup.getvalue())["selected_secret_backend"], "local_env")

        buf_pending = io.StringIO()
        with (
            patch(
                "adapters.onboarding.run_guided_setup",
                return_value={"status": "needs_setup", "ready": False, "catalogs_mutated": False},
            ),
            redirect_stdout(buf_pending),
        ):
            rc_pending = model_check_cli_main(["--setup"])
        self.assertEqual(rc_pending, 1)
        self.assertEqual(json.loads(buf_pending.getvalue())["status"], "needs_setup")

        buf_gate = io.StringIO()
        with (
            patch("adapters.model_check.run_drafter_checker_gate_loop", side_effect=fake_gate),
            redirect_stdout(buf_gate),
        ):
            rc_gate = model_check_cli_main(
                [
                    "--gate-loop",
                    "--auto-probe",
                    "--secret-backend",
                    "os_keyring",
                    "--delegation-tier",
                    "routine_local",
                    "--prompt",
                    "Verify auto-probe forwarding.",
                ]
            )
        self.assertEqual(rc_gate, 0)
        self.assertTrue(captured_gate["auto_probe"])
        self.assertEqual(captured_gate["preferred_secret_backend"], "os_keyring")

    def test_guided_setup_skip_slot_and_keyring_error_handling(self) -> None:
        """Guided setup handles 'skip' cleanly and surfaces keyring OSError without leaking keys."""
        models_cat = _synthetic_models_catalog()
        bw_res = BitwardenSecretResolver(
            command_runner=lambda _a: BitwardenCommandResult(127, "", "bw cli absent")
        )
        kr_res = OsKeyringSecretResolver(keyring_getter=lambda _s, _a: None)
        env_res = EnvSecretResolver(env_getter=lambda _k: None)
        registry = SecretResolverRegistry(
            [bw_res, kr_res, env_res], secrets_catalog=self.secrets_catalog
        )

        skip_answers = iter(["2", "skip"])
        skip_summary = run_guided_setup(
            models_cat,
            secrets_catalog=self.secrets_catalog,
            onboarding_profiles=self.onboarding_profiles,
            input_fn=lambda _p: next(skip_answers),
            probe_transport=_offline_probe,
            secret_resolver=registry,
            output_fn=lambda _line: None,
        )
        self.assertEqual(skip_summary["selected_secret_backend"], "os_keyring")
        self.assertIsNone(skip_summary["target_slot_id"])
        self.assertFalse(skip_summary["ready"])
        self.assertFalse(skip_summary["catalogs_mutated"])

        def fail_setter(_svc: str, _acct: str, _val: str) -> None:
            raise OSError("desktop keyring locked")

        err_secret = "gsk_locked_keyring_token_555566667777"
        err_answers = iter(["os_keyring", "1"])
        err_lines: list[str] = []
        err_summary = run_guided_setup(
            models_cat,
            secrets_catalog=self.secrets_catalog,
            onboarding_profiles=self.onboarding_profiles,
            input_fn=lambda _p: next(err_answers),
            secret_input_fn=lambda _p: err_secret,
            keyring_setter=fail_setter,
            probe_transport=_offline_probe,
            secret_resolver=registry,
            output_fn=err_lines.append,
        )
        self.assertFalse(err_summary["credential_stored"])
        self.assertIn("locked", err_summary["backend_setup"]["error"])
        self.assertNotIn(err_secret, json.dumps(err_summary))
        self.assertNotIn(err_secret, "\n".join(err_lines))

    def test_module_caps_complexity_boundaries_hardcoding_and_ui_roadmap_slice(self) -> None:
        """Verify line caps, McCabe <= 10, boundaries, zero hardcoding, and UI roadmap schema."""
        paths = [
            Path("adapters/onboarding_parts/discovery.py"),
            Path("adapters/onboarding_parts/setup_wizard.py"),
            Path("adapters/model_check_parts/cli.py"),
            Path("adapters/model_check_parts/gate_loop.py"),
        ]
        self.assertLessEqual(len(paths[0].read_text(encoding="utf-8").splitlines()), 400)
        self.assertLessEqual(len(paths[1].read_text(encoding="utf-8").splitlines()), 400)
        self.assertLessEqual(len(paths[2].read_text(encoding="utf-8").splitlines()), 400)
        self.assertLessEqual(len(paths[3].read_text(encoding="utf-8").splitlines()), 400)
        self.assertEqual(module_boundary_check(), [])
        self.assertEqual(complexity_cap_check(paths, max_complexity=10), [])
        self.assertEqual(static_security_scan(paths), [])

        forbidden = (
            "_DESKTOP_DEFAULT",
            "local_gpu_default",
            "cloud_groq_fast",
            "cloud_nvidia_nim_default",
            "api.groq.com",
            "integrate.api.nvidia.com",
            "localhost:11434",
        )
        for mod_path in paths:
            text = mod_path.read_text(encoding="utf-8")
            for tok in forbidden:
                self.assertNotIn(tok, text, f"hardcoded token {tok!r} in {mod_path}")

        roadmap, rm_err = load_catalog_payload(ROADMAP_PATH)
        completed, comp_err = load_catalog_payload(ROADMAP_COMPLETED_PATH)
        self.assertIsNone(rm_err)
        self.assertIsNone(comp_err)
        assert isinstance(roadmap, Mapping)
        assert isinstance(completed, Mapping)
        self.assertEqual(validate_payload(dict(roadmap), load_schema(ROADMAP_SCHEMA_PATH)), [])

        by_id = {s["slice_id"]: s for s in roadmap["slices"]}
        done_by_id = {s["slice_id"]: s for s in completed["completed_slices"]}
        self.assertNotIn("open-webui-edge-bridge", by_id)
        self.assertNotIn("zero-prereq-onboarding-and-runtime-discovery", by_id)
        self.assertIn("thin-local-ui-and-edge-bridge", by_id)
        self.assertEqual(
            done_by_id["zero-prereq-onboarding-and-runtime-discovery"]["status"],
            "completed",
        )
        ui_slice = by_id["thin-local-ui-and-edge-bridge"]
        self.assertIn("catalogs/frontends.json", ui_slice["catalog_impacts"])
        self.assertIn("zero-Docker", ui_slice["objective"])
        self.assertIn("Open WebUI", ui_slice["objective"])
        self.assertEqual(set(by_id).intersection(set(done_by_id)), set())


if __name__ == "__main__":
    unittest.main()
