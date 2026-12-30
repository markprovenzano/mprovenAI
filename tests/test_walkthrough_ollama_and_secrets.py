"""Unit tests for Ollama readiness prompting, setup walkthroughs, and multi-backend secrets."""

from __future__ import annotations

import json
import tempfile
import types
import unittest
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters import (
    REDACTED_SECRET_PLACEHOLDER,
    AdapterTransportError,
    BitwardenCommandResult,
    BitwardenSecretResolver,
    EnvSecretResolver,
    HttpTransportResponse,
    OsKeyringSecretResolver,
    SecretValue,
    assess_ollama_readiness,
    build_default_secret_resolver_registry,
    build_end_user_setup_walkthrough,
    build_live_execution_handler,
    build_non_technical_onboarding_guide,
    list_secret_backend_options,
    verify_guided_secret_onboarding,
)

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    module_boundary_check,
    scan_text_for_secrets,
    static_security_scan,
)
from mprovenAI.harness.gates import negative_framing_detector
from mprovenAI.harness.harness import run_step
from mprovenAI.harness.onboarding import get_onboarding_preset
from mprovenAI.harness.runtime_policy import RL_TRAJECTORY_SCHEMA_PATH
from mprovenAI.harness.validate import (
    STEP_DECISION_SCHEMA_PATH,
    build_step_decision,
    load_schema,
    validate_payload,
)


def _load_catalog(path: str) -> dict[str, Any]:
    data, err = load_catalog_payload(Path(path))
    if err is not None or data is None:
        raise AssertionError(f"failed to load catalog {path}: {err}")
    return data


class TestOllamaReadinessPromptingAndWalkthrough(unittest.TestCase):
    """Verify Ollama availability is prompted explicitly with local vs. cloud fallback paths."""

    def test_assess_ollama_readiness_prompts_explicitly_without_assuming_ollama_running(
        self,
    ) -> None:
        """Default call requests explicit user confirmation and presents all four runtime paths."""
        models_catalog = _load_catalog("catalogs/models.json")
        secrets_catalog = _load_catalog("catalogs/secrets.json")

        prompt_card = assess_ollama_readiness(models_catalog, secrets_catalog=secrets_catalog)
        self.assertEqual(prompt_card["status"], "prompt_required")
        self.assertIs(prompt_card["ollama_assumed_running"], False)
        self.assertIsNone(prompt_card["ollama_available"])
        self.assertEqual(prompt_card["recommended_path"], "prompt_user")
        self.assertIn("Is Ollama currently installed and running", prompt_card["prompt_question"])
        choice_ids = [choice["choice_id"] for choice in prompt_card["choices"]]
        self.assertEqual(
            choice_ids,
            ["local_ollama", "start_local_ollama", "alternate_local_server", "cloud_fallback"],
        )
        self.assertIn("local_ollama_qwen3_8_27b", prompt_card["ollama_slots"])
        self.assertIn("local_openai_compatible_workstation", prompt_card["alternate_local_slots"])
        self.assertIn("cloud_fast_routine_routed", prompt_card["cloud_fallback_slots"])

        # Confirming Ollama is offline cleanly recommends cloud/alternate fallback paths.
        offline_card = assess_ollama_readiness(
            models_catalog,
            secrets_catalog=secrets_catalog,
            ollama_running=False,
        )
        self.assertEqual(offline_card["status"], "fallback_recommended")
        self.assertIs(offline_card["ollama_available"], False)
        self.assertEqual(offline_card["recommended_path"], "cloud_fallback")
        self.assertIn("Bitwarden", offline_card["guidance"])

        # Confirming Ollama is running selects local Ollama path cleanly.
        ready_card = assess_ollama_readiness(
            models_catalog,
            secrets_catalog=secrets_catalog,
            ollama_running=True,
        )
        self.assertEqual(ready_card["status"], "local_ready")
        self.assertIs(ready_card["ollama_available"], True)
        self.assertEqual(ready_card["recommended_path"], "local_ollama")

    def test_assess_ollama_readiness_opt_in_probe_handles_reachable_and_offline_endpoints(
        self,
    ) -> None:
        """Opt-in probe reports discovered models when reachable and fallback guidance offline."""
        models_catalog = _load_catalog("catalogs/models.json")
        secrets_catalog = _load_catalog("catalogs/secrets.json")

        def ok_probe(
            _url: str, _headers: Mapping[str, str], _timeout: int
        ) -> HttpTransportResponse:
            return HttpTransportResponse(
                status_code=200,
                body=json.dumps({"data": [{"id": "synth-local:7b-instruct"}]}),
                headers={},
                latency_ms=11,
            )

        probed_ok = assess_ollama_readiness(
            models_catalog,
            secrets_catalog=secrets_catalog,
            probe_endpoint=True,
            probe_transport=ok_probe,
        )
        self.assertEqual(probed_ok["status"], "local_ready")
        self.assertIs(probed_ok["ollama_available"], True)
        self.assertIn("synth-local:7b-instruct", probed_ok["guidance"])
        assert probed_ok["endpoint_probe"] is not None
        self.assertTrue(probed_ok["endpoint_probe"]["reachable"])

        def offline_probe(
            url: str, _headers: Mapping[str, str], _timeout: int
        ) -> HttpTransportResponse:
            raise AdapterTransportError(
                f"connection refused at {url}", failure_id="model_unavailable"
            )

        probed_offline = assess_ollama_readiness(
            models_catalog,
            secrets_catalog=secrets_catalog,
            probe_endpoint=True,
            probe_transport=offline_probe,
        )
        self.assertEqual(probed_offline["status"], "fallback_recommended")
        self.assertIs(probed_offline["ollama_available"], False)
        assert probed_offline["endpoint_probe"] is not None
        self.assertFalse(probed_offline["endpoint_probe"]["reachable"])

        # Bare http://localhost:11434 falls back cleanly across 404 to /api/tags.
        def bare_ollama_tags_probe(
            url: str, _headers: Mapping[str, str], _timeout: int
        ) -> HttpTransportResponse:
            if url == "http://localhost:11434/api/tags":
                return HttpTransportResponse(
                    status_code=200,
                    body=json.dumps({"models": [{"name": "synth-local:32b"}]}),
                    headers={},
                    latency_ms=7,
                )
            return HttpTransportResponse(status_code=404, body="404 page not found", headers={})

        probed_bare_ollama = assess_ollama_readiness(
            models_catalog,
            secrets_catalog=secrets_catalog,
            probe_endpoint=True,
            endpoint_url_override="http://localhost:11434",
            probe_transport=bare_ollama_tags_probe,
        )
        self.assertEqual(probed_bare_ollama["status"], "local_ready")
        self.assertIs(probed_bare_ollama["ollama_available"], True)
        self.assertIn("synth-local:32b", probed_bare_ollama["guidance"])
        assert probed_bare_ollama["endpoint_probe"] is not None
        self.assertTrue(probed_bare_ollama["endpoint_probe"]["fallback_used"])
        self.assertEqual(
            probed_bare_ollama["endpoint_probe"]["url"],
            "http://localhost:11434/api/tags",
        )

    def test_end_user_walkthrough_and_preset_guides_are_catalog_driven_and_positively_framed(
        self,
    ) -> None:
        """Walkthrough ranks Bitwarden preferred + OS keyring/env fast paths from secrets.json."""
        models_catalog = _load_catalog("catalogs/models.json")
        secrets_catalog = _load_catalog("catalogs/secrets.json")

        walkthrough = build_end_user_setup_walkthrough(models_catalog, secrets_catalog)
        self.assertEqual(walkthrough["preferred_secret_backend"], "bitwarden")
        self.assertEqual(walkthrough["fast_path_secret_backends"], ["os_keyring", "local_env"])
        self.assertEqual(len(walkthrough["steps"]), 4)
        self.assertEqual(walkthrough["ollama_readiness"]["status"], "prompt_required")
        self.assertEqual(
            [opt["adapter_id"] for opt in walkthrough["secret_backend_options"]],
            ["bitwarden", "os_keyring", "local_env", "openbao", "infisical"],
        )
        # Positive framing holds across walkthrough payloads and docs.
        self.assertEqual(negative_framing_detector(json.dumps(walkthrough)), [])

        # Reordering preference_rank in a catalog copy dynamically shifts recommendations.
        reordered = json.loads(json.dumps(secrets_catalog))
        for item in reordered["adapters"]:
            if item["id"] == "os_keyring":
                item["preference_rank"] = 1
                item["recommended_tier"] = "preferred"
            elif item["id"] == "bitwarden":
                item["preference_rank"] = 2
                item["recommended_tier"] = "fast_path"
        reordered_options = list_secret_backend_options(reordered)
        self.assertEqual(reordered_options[0]["adapter_id"], "os_keyring")
        reordered_walk = build_end_user_setup_walkthrough(models_catalog, reordered)
        self.assertEqual(reordered_walk["preferred_secret_backend"], "os_keyring")

        # Onboarding guide for local_ollama_model surfaces explicit readiness_prompt.
        ollama_preset = get_onboarding_preset("local_ollama_model")
        cloud_preset = get_onboarding_preset("cloud_routed_model")
        assert ollama_preset is not None and cloud_preset is not None
        ollama_guide = build_non_technical_onboarding_guide(
            ollama_preset, secrets_catalog=secrets_catalog
        )
        self.assertIsNotNone(ollama_guide["readiness_prompt"])
        cloud_guide = build_non_technical_onboarding_guide(
            cloud_preset, secrets_catalog=secrets_catalog
        )
        self.assertIsNone(cloud_guide["readiness_prompt"])
        self.assertEqual(cloud_guide["secret_store_options"][0]["adapter_id"], "bitwarden")


class TestMultiBackendSecretResolversAndRedaction(unittest.TestCase):
    """Verify Bitwarden, OS keyring, and local_env resolvers plus strict SecretValue redaction."""

    def test_bitwarden_resolver_reads_password_field_and_notes_with_redaction_and_status(
        self,
    ) -> None:
        """BitwardenSecretResolver resolves items safely, checks status, and redacts errors."""
        pw_secret = "".join(["sk-proj-", "B" * 24])
        field_secret = "".join(["sk-proj-", "C" * 24])
        note_secret = "".join(["sk-proj-", "D" * 24])
        bw_session = "synthetic-bw-session-token"
        captured_cmds: list[list[str]] = []
        item_responses: dict[str, BitwardenCommandResult] = {
            "mprovenAI/workspace/cloud_key": BitwardenCommandResult(
                0, json.dumps({"login": {"password": pw_secret}}), ""
            ),
            "mprovenAI/workspace/custom_key": BitwardenCommandResult(
                0,
                json.dumps({"fields": [{"name": "custom_key", "value": field_secret}]}),
                "",
            ),
            "mprovenAI/workspace/note_key": BitwardenCommandResult(
                0, json.dumps({"notes": note_secret}), ""
            ),
            "mprovenAI/workspace/locked_key": BitwardenCommandResult(
                1, "", f"Vault is locked ({pw_secret})"
            ),
        }

        def fake_bw(args: Sequence[str]) -> BitwardenCommandResult:
            cmd = list(args)
            captured_cmds.append(cmd)
            if cmd[0] == "status":
                return BitwardenCommandResult(0, json.dumps({"status": "unlocked"}), "")
            if cmd[:2] == ["get", "item"]:
                return item_responses.get(cmd[2], BitwardenCommandResult(1, "", "Not found."))
            return BitwardenCommandResult(1, "", "Unsupported command")

        resolver = BitwardenSecretResolver(
            command_runner=fake_bw,
            session_getter={"BW_SESSION": bw_session}.get,
        )
        readiness = resolver.check_backend_readiness()
        self.assertTrue(readiness["available"])
        self.assertTrue(readiness["unlocked"])
        self.assertEqual(readiness["vault_status"], "unlocked")
        self.assertIn("--session", captured_cmds[0])

        val_pw = resolver.resolve("secret://bitwarden/workspace/cloud_key")
        self.assertIsInstance(val_pw, SecretValue)
        self.assertEqual(val_pw.reveal(), pw_secret)
        self.assertEqual(str(val_pw), REDACTED_SECRET_PLACEHOLDER)
        self.assertNotIn(pw_secret, repr(val_pw))

        self.assertEqual(
            resolver.resolve("secret://bitwarden/workspace/custom_key").reveal(),
            field_secret,
        )
        self.assertEqual(
            resolver.resolve("secret://bitwarden/workspace/note_key").reveal(),
            note_secret,
        )

        # Locked vault raises PermissionError without leaking raw stderr tokens.
        with self.assertRaises(PermissionError) as locked_ctx:
            resolver.resolve("secret://bitwarden/workspace/locked_key")
        self.assertNotIn(pw_secret, str(locked_ctx.exception))

        # Missing item raises KeyError; wrong env or adapter raises PermissionError.
        with self.assertRaises(KeyError):
            resolver.resolve("secret://bitwarden/workspace/absent_key")
        with self.assertRaises(PermissionError):
            resolver.resolve("secret://bitwarden/workspace/cloud_key", environment="cloud_computer")
        with self.assertRaises(PermissionError):
            resolver.resolve("secret://local_env/workspace/cloud_key")

        # Missing CLI reports cli_missing cleanly and raises OSError on resolve.
        missing_bw = BitwardenSecretResolver(
            command_runner=lambda _args: BitwardenCommandResult(127, "", "not found")
        )
        missing_status = missing_bw.check_backend_readiness()
        self.assertFalse(missing_status["available"])
        self.assertEqual(missing_status["vault_status"], "cli_missing")
        with self.assertRaises(OSError):
            missing_bw.resolve("secret://bitwarden/workspace/cloud_key")

    def test_os_keyring_resolver_supports_getter_lazy_module_and_missing_package(self) -> None:
        """OsKeyringSecretResolver resolves desktop keychain items cleanly with redaction."""
        kr_secret = "".join(["sk-proj-", "K" * 24])
        store: dict[tuple[str, str], str] = {("mprovenAI:workspace", "desktop_key"): kr_secret}

        # 1. Direct injected getter fast path.
        getter_resolver = OsKeyringSecretResolver(
            keyring_getter=lambda svc, acct: store.get((svc, acct))
        )
        self.assertEqual(
            getter_resolver.expected_service_and_account(
                "secret://os_keyring/workspace/desktop_key"
            ),
            ("mprovenAI:workspace", "desktop_key"),
        )
        self.assertTrue(getter_resolver.check_backend_readiness()["available"])
        val = getter_resolver.resolve("secret://os_keyring/workspace/desktop_key")
        self.assertEqual(val.reveal(), kr_secret)
        self.assertEqual(str(val), REDACTED_SECRET_PLACEHOLDER)
        with self.assertRaises(KeyError):
            getter_resolver.resolve("secret://os_keyring/workspace/absent_key")
        with self.assertRaises(PermissionError):
            getter_resolver.resolve(
                "secret://os_keyring/workspace/desktop_key", environment="cloud_computer"
            )

        # 2. Lazy module loader path with simulated keyring package.
        fake_mod = types.SimpleNamespace(
            get_keyring=types.SimpleNamespace,
            get_password=lambda svc, acct: store.get((svc, acct)),
        )
        mod_resolver = OsKeyringSecretResolver(module_loader=lambda _name: fake_mod)
        self.assertTrue(mod_resolver.check_backend_readiness()["available"])
        self.assertEqual(
            mod_resolver.resolve("secret://os_keyring/workspace/desktop_key").reveal(),
            kr_secret,
        )

        # 3. Missing optional keyring package reports actionable guidance and raises OSError.
        def missing_loader(name: str) -> Any:
            raise ModuleNotFoundError(name)

        absent_resolver = OsKeyringSecretResolver(module_loader=missing_loader)
        absent_status = absent_resolver.check_backend_readiness()
        self.assertFalse(absent_status["available"])
        self.assertIn("pip install keyring", absent_status["guidance"])
        with self.assertRaises(OSError):
            absent_resolver.resolve("secret://os_keyring/workspace/desktop_key")

    def test_unified_registry_and_guided_secret_onboarding_across_all_three_backends(self) -> None:
        """Default registry resolves Bitwarden, OS keyring, and local_env with lookup hints."""
        secrets_catalog = _load_catalog("catalogs/secrets.json")
        bw_secret = "".join(["sk-proj-", "E" * 24])
        kr_secret = "".join(["sk-proj-", "F" * 24])
        env_secret = "".join(["sk-proj-", "G" * 24])

        bw = BitwardenSecretResolver(
            command_runner=lambda args: (
                BitwardenCommandResult(0, json.dumps({"login": {"password": bw_secret}}), "")
                if args[:3] == ["get", "item", "mprovenAI/workspace/bw_key"]
                else BitwardenCommandResult(1, "", "Not found")
            )
        )
        kr = OsKeyringSecretResolver(
            keyring_getter=lambda svc, acct: (
                kr_secret if (svc, acct) == ("mprovenAI:workspace", "kr_key") else None
            )
        )
        env = EnvSecretResolver(env_getter={"MPROVENAI_SECRET_WORKSPACE_ENV_KEY": env_secret}.get)
        registry = build_default_secret_resolver_registry(
            secrets_catalog=secrets_catalog,
            bitwarden_resolver=bw,
            os_keyring_resolver=kr,
            env_resolver=env,
        )
        self.assertEqual(
            registry.registered_adapter_ids,
            ("bitwarden", "local_env", "os_keyring"),
        )

        for adapter_id, key_name, expected_hint, raw_secret in (
            ("bitwarden", "bw_key", "bitwarden_item:mprovenAI/workspace/bw_key", bw_secret),
            ("os_keyring", "kr_key", "os_keyring:mprovenAI:workspace/kr_key", kr_secret),
            ("local_env", "env_key", "env:MPROVENAI_SECRET_WORKSPACE_ENV_KEY", env_secret),
        ):
            report = verify_guided_secret_onboarding(
                adapter_id=adapter_id,
                scope="workspace",
                key_name=key_name,
                secrets_catalog=secrets_catalog,
                secret_resolver=registry,
                probe_resolve=True,
            )
            self.assertTrue(report["ready"], report["errors"])
            self.assertTrue(report["resolved"])
            self.assertEqual(report["expected_lookup_hint"], expected_hint)
            self.assertNotIn(raw_secret, repr(report))

        # Missing Bitwarden item surfaces redacted lookup hint without revealing secrets.
        missing_bw = verify_guided_secret_onboarding(
            adapter_id="bitwarden",
            scope="workspace",
            key_name="missing_key",
            secrets_catalog=secrets_catalog,
            secret_resolver=registry,
            probe_resolve=True,
        )
        self.assertFalse(missing_bw["ready"])
        self.assertIn("mprovenAI/workspace/missing_key", " ".join(missing_bw["errors"]))


class TestLiveMockedExecutionWithBitwardenAndKeyringFallback(unittest.TestCase):
    """Verify end-to-end harness execution when local Ollama is offline and cloud uses secrets."""

    def test_offline_ollama_falls_back_to_bitwarden_and_keyring_authenticated_cloud_slots(
        self,
    ) -> None:
        """Offline local Ollama falls over to Bitwarden/keyring cloud slots with full redaction."""
        models_catalog = _load_catalog("catalogs/models.json")
        secrets_catalog = _load_catalog("catalogs/secrets.json")
        step_schema = load_schema(STEP_DECISION_SCHEMA_PATH)
        traj_schema = load_schema(RL_TRAJECTORY_SCHEMA_PATH)

        bw_secret = "".join(["sk-proj-", "H" * 24])
        kr_secret = "".join(["sk-proj-", "J" * 24])

        # Configure cloud_fast_routine_routed with Bitwarden and cloud_reasoning with OS keyring.
        custom_models = json.loads(json.dumps(models_catalog))
        for entry in custom_models["models"]:
            if entry["model_id"] == "cloud_fast_routine_routed":
                entry["secret_ref"] = "secret://bitwarden/workspace/cloud_fast_key"
            elif entry["model_id"] == "cloud_reasoning_high_stakes":
                entry["secret_ref"] = "secret://os_keyring/workspace/cloud_reasoning_key"

        bw = BitwardenSecretResolver(
            command_runner=lambda args: (
                BitwardenCommandResult(0, json.dumps({"login": {"password": bw_secret}}), "")
                if args[:3] == ["get", "item", "mprovenAI/workspace/cloud_fast_key"]
                else BitwardenCommandResult(1, "", "Not found")
            )
        )
        kr = OsKeyringSecretResolver(
            keyring_getter=lambda svc, acct: (
                kr_secret if (svc, acct) == ("mprovenAI:workspace", "cloud_reasoning_key") else None
            )
        )
        registry = build_default_secret_resolver_registry(
            secrets_catalog=secrets_catalog,
            bitwarden_resolver=bw,
            os_keyring_resolver=kr,
        )

        captured_headers: list[dict[str, str]] = []

        def transport(
            url: str,
            headers: Mapping[str, str],
            body: bytes,
            _timeout: int,
        ) -> HttpTransportResponse:
            if "localhost:" in url:
                raise ConnectionError(f"Ollama or local endpoint offline at {url}")
            captured_headers.append(dict(headers))
            decoded = json.loads(body.decode("utf-8"))
            delta = build_step_decision(
                phase_delta="COMPLETE",
                handoff_summary=f"Outcome: completed cleanly via {decoded['model']}.",
                decision_status="proceed",
            )
            return HttpTransportResponse(
                status_code=200,
                body=json.dumps(
                    {
                        "choices": [{"message": {"content": json.dumps(delta)}}],
                        "usage": {"prompt_tokens": 110, "completion_tokens": 45},
                    }
                ),
                headers={"Content-Type": "application/json"},
                latency_ms=22,
            )

        handler = build_live_execution_handler(
            custom_models,
            secrets_catalog=secrets_catalog,
            secret_resolver=registry,
            output_schema=step_schema,
            endpoint_url_overrides={
                "cloud_fast_routine_routed": "https://fast.example.internal/v1",
                "cloud_reasoning_high_stakes": "https://reasoning.example.internal/v1",
            },
            upstream_model_overrides={
                "cloud_fast_routine_routed": "cloud-fast-v1",
                "cloud_reasoning_high_stakes": "cloud-reasoning-v1",
            },
            http_transport=transport,
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            # 1. Routine step when Ollama is offline fails over cleanly to Bitwarden cloud slot.
            routine_ledger = root / "routine.json"
            routine_res = run_step(
                ledger_path=routine_ledger,
                skill_names=(),
                handler=handler,
                goal={"complexity": "minimal", "delegation_tier": "routine_local"},
                allow_planned_models=True,
                require_model_slot=True,
            )
            self.assertEqual(routine_res["status"], "committed", routine_res)
            self.assertEqual(captured_headers[-1]["Authorization"], f"Bearer {bw_secret}")
            self.assertNotIn(bw_secret, routine_ledger.read_text(encoding="utf-8"))
            self.assertNotIn(bw_secret, repr(routine_res))
            self.assertEqual(scan_text_for_secrets(json.dumps(routine_res)), [])
            self.assertEqual(validate_payload(routine_res["telemetry_events"][0], traj_schema), [])

            # 2. High-stakes step resolves OS keyring credential strictly at outbound HTTP edge.
            complex_ledger = root / "complex.json"
            complex_res = run_step(
                ledger_path=complex_ledger,
                skill_names=(),
                handler=handler,
                approval_callback=lambda _payload: True,
                goal={
                    "complexity": "high_stakes",
                    "task_priority": "critical",
                    "delegation_tier": "complex_reasoning",
                    "required_capabilities": ["extended_reasoning"],
                },
                allow_planned_models=True,
                require_model_slot=True,
            )
            self.assertEqual(complex_res["status"], "committed", complex_res)
            self.assertEqual(captured_headers[-1]["Authorization"], f"Bearer {kr_secret}")
            self.assertNotIn(kr_secret, complex_ledger.read_text(encoding="utf-8"))
            self.assertNotIn(kr_secret, repr(complex_res))
            self.assertEqual(scan_text_for_secrets(json.dumps(complex_res)), [])

        # Confirm layered purity, complexity cap, and static security scan pass cleanly.
        py_files = sorted([*Path("src/mprovenAI").rglob("*.py"), *Path("adapters").rglob("*.py")])
        self.assertEqual(module_boundary_check(), [])
        self.assertEqual(complexity_cap_check(py_files, max_complexity=10), [])
        self.assertEqual(static_security_scan(py_files), [])


if __name__ == "__main__":
    unittest.main()
