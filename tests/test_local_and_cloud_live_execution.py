"""Tests for cloud/local live readiness, secret:// redaction, fallback, and candidate drafting."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters import (
    REDACTED_SECRET_PLACEHOLDER,
    BitwardenCommandResult,
    BitwardenSecretResolver,
    EnvSecretResolver,
    GenericCatalogModelAdapter,
    HttpTransportResponse,
    OsKeyringSecretResolver,
    build_default_secret_resolver_registry,
    build_live_execution_handler,
    parse_secret_ref,
    validate_model_onboarding_bundle,
    verify_guided_model_onboarding,
)

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    module_boundary_check,
    scan_text_for_secrets,
    static_security_scan,
)
from mprovenAI.harness.harness import load_state, run_step
from mprovenAI.harness.onboarding import draft_planned_candidate_batch
from mprovenAI.harness.runtime_policy import RL_TRAJECTORY_SCHEMA_PATH, ROADBLOCK_SCHEMA_PATH
from mprovenAI.harness.validate import (
    STEP_DECISION_SCHEMA_PATH,
    build_step_decision,
    load_schema,
    validate_payload,
)


def _load_json(path: str) -> dict[str, Any]:
    data, err = load_catalog_payload(Path(path))
    if err is not None or data is None:
        raise AssertionError(f"failed to load catalog {path}: {err}")
    return data


def _catalog_sha256_snapshot() -> dict[str, str]:
    """Capture SHA-256 hashes of all JSON catalogs to confirm zero mutations during tests."""
    return {
        str(p): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(Path("catalogs").rglob("*.json"))
    }


def _ok_completion_response(model_name: str) -> HttpTransportResponse:
    delta = build_step_decision(
        phase_delta="COMPLETE",
        handoff_summary=f"Outcome: completed microstep cleanly via {model_name}.",
        decision_status="proceed",
    )
    return HttpTransportResponse(
        status_code=200,
        body=json.dumps(
            {
                "choices": [{"message": {"content": json.dumps(delta)}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 45},
            }
        ),
        headers={"Content-Type": "application/json"},
        latency_ms=18,
    )


def _write_unpaused_models(root: Path, models_catalog: Mapping[str, Any]) -> Path:
    path = root / "models_unpaused.json"
    entries = [
        {**m, "status": "planned"} if m.get("status") == "paused" else m
        for m in models_catalog["models"]
    ]
    path.write_text(json.dumps({"models": entries}), encoding="utf-8")
    return path


class TestCloudAndLocalLiveReadinessAndSecretRedaction(unittest.TestCase):
    """Verify NIM/Groq cloud slots, Ollama slots, secret:// overrides, and fallback."""

    def test_cloud_secret_resolution_overrides_and_nvidia_groq_redaction(self) -> None:
        """Cloud slots resolve Bitwarden/OS keyring/local_env overrides while redacting raw keys."""
        models_catalog = _load_json("catalogs/models.json")
        secrets_catalog = _load_json("catalogs/secrets.json")
        by_id = {entry["model_id"]: entry for entry in models_catalog["models"]}

        # Synthetic NVIDIA NIM (nvapi-) and Groq (gsk_) credentials built dynamically.
        nim_key = "".join(["nvapi-", "N" * 28])
        groq_key = "".join(["gsk_", "G" * 28])
        env_key = "".join(["nvapi-", "E" * 28])

        # 1. Deterministic secret scanner catches both NVIDIA NIM and Groq raw key patterns.
        self.assertIn("nvidia_nim_api_key", scan_text_for_secrets(nim_key))
        self.assertIn("groq_api_key", scan_text_for_secrets(groq_key))

        # 2. parse_secret_ref and onboarding checks redact raw credentials rather than echoing them.
        with self.assertRaises(ValueError) as bad_ctx:
            parse_secret_ref(nim_key)
        self.assertNotIn(nim_key, str(bad_ctx.exception))
        self.assertIn(REDACTED_SECRET_PLACEHOLDER, str(bad_ctx.exception))

        bw = BitwardenSecretResolver(
            command_runner=lambda args: (
                BitwardenCommandResult(0, json.dumps({"login": {"password": nim_key}}), "")
                if args[:3] == ["get", "item", "mprovenAI/workspace/nvidia_nim_api_key"]
                else BitwardenCommandResult(1, "", "Not found")
            )
        )
        kr = OsKeyringSecretResolver(
            keyring_getter=lambda svc, acct: (
                groq_key if (svc, acct) == ("mprovenAI:workspace", "groq_api_key") else None
            )
        )
        env = EnvSecretResolver(
            env_getter={"MPROVENAI_SECRET_WORKSPACE_NIM_FALLBACK_KEY": env_key}.get
        )
        registry = build_default_secret_resolver_registry(
            secrets_catalog=secrets_catalog,
            bitwarden_resolver=bw,
            os_keyring_resolver=kr,
            env_resolver=env,
        )

        # Raw key accidentally passed via secret_ref_override is blocked and redacted everywhere.
        raw_leak_check = verify_guided_model_onboarding(
            by_id["cloud_openai_compatible_direct"],
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            secret_resolver=registry,
            endpoint_url_override="https://integrate.api.nvidia.com/v1",
            secret_ref_override=nim_key,
        )
        self.assertFalse(raw_leak_check["ready"])
        self.assertNotIn(nim_key, repr(raw_leak_check))
        self.assertIn(REDACTED_SECRET_PLACEHOLDER, repr(raw_leak_check))

        # 3. Valid secret_ref_overrides resolve across Bitwarden, OS keyring, and local_env.
        seen_probes: list[dict[str, Any]] = []

        def cloud_probe(
            url: str, headers: Mapping[str, str], _timeout: int
        ) -> HttpTransportResponse:
            seen_probes.append({"url": url, "headers": dict(headers)})
            if "error-echo" in url:
                return HttpTransportResponse(
                    status_code=500,
                    body=f"upstream error exposing {nim_key} and {groq_key}",
                    headers={},
                )
            return HttpTransportResponse(
                status_code=200,
                body=json.dumps({"data": [{"id": "meta/llama-3.3-70b-instruct"}]}),
                headers={},
                latency_ms=24,
            )

        nim_report = verify_guided_model_onboarding(
            by_id["cloud_openai_compatible_direct"],
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            secret_resolver=registry,
            probe_secret=True,
            endpoint_url_override="https://integrate.api.nvidia.com/v1",
            upstream_model_override="meta/llama-3.3-70b-instruct",
            secret_ref_override="secret://bitwarden/workspace/nvidia_nim_api_key",
            probe_endpoint=True,
            probe_transport=cloud_probe,
        )
        self.assertTrue(nim_report["ready"], nim_report["issues"])
        self.assertTrue(nim_report["secret_resolved"])
        self.assertEqual(seen_probes[-1]["headers"]["Authorization"], f"Bearer {nim_key}")
        self.assertNotIn(nim_key, repr(nim_report))

        groq_report = verify_guided_model_onboarding(
            by_id["cloud_fast_routine_routed"],
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            secret_resolver=registry,
            probe_secret=True,
            endpoint_url_override="https://api.groq.com/openai/v1",
            upstream_model_override="llama-3.3-70b-versatile",
            secret_ref_override="secret://os_keyring/workspace/groq_api_key",
            probe_endpoint=True,
            probe_transport=cloud_probe,
        )
        self.assertTrue(groq_report["ready"], groq_report["issues"])
        self.assertTrue(groq_report["secret_resolved"])
        self.assertEqual(seen_probes[-1]["headers"]["Authorization"], f"Bearer {groq_key}")
        self.assertNotIn(groq_key, repr(groq_report))

        # Edge transport error excerpts redact both NVIDIA NIM and Groq tokens cleanly.
        echo_err = verify_guided_model_onboarding(
            by_id["cloud_openai_compatible_direct"],
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            secret_resolver=registry,
            endpoint_url_override="https://error-echo.example.internal/v1",
            secret_ref_override="secret://local_env/workspace/nim_fallback_key",
            probe_endpoint=True,
            probe_transport=cloud_probe,
        )
        self.assertFalse(echo_err["ready"])
        self.assertNotIn(nim_key, repr(echo_err))
        self.assertNotIn(groq_key, repr(echo_err))
        self.assertNotIn(env_key, repr(echo_err))
        self.assertIn(REDACTED_SECRET_PLACEHOLDER, repr(echo_err))

        # 4. Multi-slot bundle validates local Ollama (fast + heavy reasoning) + cloud together.
        adapter = GenericCatalogModelAdapter.for_catalog_models(models_catalog)
        bundle = validate_model_onboarding_bundle(
            [
                by_id["local_ollama_qwen3_8b"],
                by_id["local_ollama_qwen3_8_27b"],
                by_id["local_ollama_qwen3_32b"],
                by_id["cloud_openai_compatible_direct"],
                by_id["cloud_fast_routine_routed"],
            ],
            adapters=adapter,
            secret_resolver=registry,
            secrets_catalog=secrets_catalog,
            probe_secrets=True,
            endpoint_url_overrides={
                "cloud_openai_compatible_direct": "https://integrate.api.nvidia.com/v1",
                "cloud_fast_routine_routed": "https://api.groq.com/openai/v1",
            },
            upstream_model_overrides={
                "local_ollama_qwen3_8b": "qwen3:8b",
                "local_ollama_qwen3_8_27b": "qwen2.5:14b",
                "local_ollama_qwen3_32b": "qwen3:32b",
            },
            secret_ref_overrides={
                "cloud_openai_compatible_direct": "secret://bitwarden/workspace/nvidia_nim_api_key",
                "cloud_fast_routine_routed": "secret://os_keyring/workspace/groq_api_key",
            },
        )
        self.assertEqual(bundle["status"], "ready", bundle)
        self.assertEqual(len(bundle["ready_slots"]), 5)
        self.assertNotIn(nim_key, repr(bundle))
        self.assertNotIn(groq_key, repr(bundle))

    def test_bidirectional_local_and_cloud_routing_fallback_and_actionable_guidance(self) -> None:
        """Local offline fails over to cloud; absent cloud key falls back to local qwen3:32b."""
        models_catalog = _load_json("catalogs/models.json")
        secrets_catalog = _load_json("catalogs/secrets.json")
        step_schema = load_schema(STEP_DECISION_SCHEMA_PATH)
        traj_schema = load_schema(RL_TRAJECTORY_SCHEMA_PATH)
        rb_schema = load_schema(ROADBLOCK_SCHEMA_PATH)

        nim_key = "".join(["nvapi-", "R" * 28])
        env_resolver = EnvSecretResolver(
            env_getter={"MPROVENAI_SECRET_WORKSPACE_NIM_KEY": nim_key}.get
        )
        registry = build_default_secret_resolver_registry(
            secrets_catalog=secrets_catalog,
            env_resolver=env_resolver,
        )

        calls: list[dict[str, Any]] = []
        offline_markers: set[str] = set()

        def live_mock_transport(
            url: str,
            headers: Mapping[str, str],
            body: bytes,
            _timeout: int,
        ) -> HttpTransportResponse:
            decoded = json.loads(body.decode("utf-8"))
            calls.append({"url": url, "headers": dict(headers), "model": decoded["model"]})
            if any(marker in url for marker in offline_markers):
                raise ConnectionError(f"endpoint offline or busy at {url}")
            return _ok_completion_response(str(decoded["model"]))

        handler = build_live_execution_handler(
            models_catalog,
            secrets_catalog=secrets_catalog,
            secret_resolver=registry,
            output_schema=step_schema,
            endpoint_url_overrides={
                "cloud_openai_compatible_direct": "https://integrate.api.nvidia.com/v1",
            },
            upstream_model_overrides={
                "local_ollama_qwen3_8b": "synth-local:8b",
                "local_ollama_qwen3_8_27b": "synth-local:14b",
                "local_ollama_qwen3_32b": "synth-local:32b",
                "cloud_openai_compatible_direct": "meta/llama-3.3-70b-instruct",
            },
            secret_ref_overrides={
                "cloud_openai_compatible_direct": "secret://local_env/workspace/nim_key",
            },
            http_transport=live_mock_transport,
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)

            # 1. Local Ollama busy/offline on standard_balanced -> cloud_openai_compatible_direct.
            offline_markers.update({"localhost:11434", "localhost:8000"})
            cloud_fallback_ledger = root / "cloud_fallback.json"
            res_cloud = run_step(
                ledger_path=cloud_fallback_ledger,
                skill_names=(),
                handler=handler,
                goal={"complexity": "standard", "delegation_tier": "standard_balanced"},
                allow_planned_models=True,
                require_model_slot=True,
            )
            self.assertEqual(res_cloud["status"], "committed", res_cloud)
            self.assertEqual(
                calls[-1]["url"], "https://integrate.api.nvidia.com/v1/chat/completions"
            )
            self.assertEqual(calls[-1]["headers"]["Authorization"], f"Bearer {nim_key}")
            self.assertEqual(
                res_cloud["telemetry_events"][0]["selected_model_id"],
                "cloud_openai_compatible_direct",
            )
            self.assertIn("local_ollama_qwen3_8_27b", res_cloud["attempted_models"])
            self.assertNotIn(nim_key, cloud_fallback_ledger.read_text(encoding="utf-8"))
            self.assertEqual(scan_text_for_secrets(json.dumps(res_cloud)), [])
            self.assertEqual(validate_payload(res_cloud["telemetry_events"][0], traj_schema), [])

            # 2. Absent cloud reasoning endpoint/key -> falls back to local qwen3:32b.
            offline_markers.clear()
            local_reasoning_ledger = root / "local_reasoning.json"
            res_local_reasoning = run_step(
                ledger_path=local_reasoning_ledger,
                skill_names=(),
                handler=handler,
                models_catalog_path=_write_unpaused_models(root, models_catalog),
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
            self.assertEqual(res_local_reasoning["status"], "committed", res_local_reasoning)
            self.assertEqual(calls[-1]["url"], "http://localhost:11434/v1/chat/completions")
            self.assertEqual(calls[-1]["model"], "synth-local:32b")
            self.assertNotIn("Authorization", calls[-1]["headers"])
            self.assertEqual(
                res_local_reasoning["telemetry_events"][0]["selected_model_id"],
                "local_ollama_qwen3_32b",
            )
            self.assertEqual(load_state(local_reasoning_ledger)["phase"], "COMPLETE")

            # 3. Local offline + cloud key absent -> blocks cleanly with actionable guidance.
            empty_handler = build_live_execution_handler(
                models_catalog,
                secrets_catalog=secrets_catalog,
                secret_resolver=build_default_secret_resolver_registry(
                    secrets_catalog=secrets_catalog,
                    bitwarden_resolver=BitwardenSecretResolver(
                        command_runner=lambda _args: BitwardenCommandResult(1, "", "vault locked"),
                        session_getter=lambda _k: None,
                    ),
                    os_keyring_resolver=OsKeyringSecretResolver(
                        keyring_getter=lambda _svc, _acct: None
                    ),
                    env_resolver=EnvSecretResolver(env_getter=lambda _k: None),
                ),
                output_schema=step_schema,
                http_transport=live_mock_transport,
            )
            offline_markers.update({"localhost:"})
            blocked_ledger = root / "blocked_all.json"
            res_blocked = run_step(
                ledger_path=blocked_ledger,
                skill_names=(),
                handler=empty_handler,
                goal={"complexity": "standard", "delegation_tier": "standard_balanced"},
                allow_planned_models=True,
                require_model_slot=True,
            )
            self.assertEqual(res_blocked["status"], "blocked")
            self.assertFalse(blocked_ledger.exists())
            guidance = str(res_blocked["user_guidance"])
            self.assertIn("Ollama", guidance)
            self.assertIn("secret_ref_overrides", guidance)
            self.assertEqual(validate_payload(res_blocked["roadblock_record"], rb_schema), [])
            self.assertEqual(validate_payload(res_blocked["telemetry_events"][0], traj_schema), [])


class TestLowStakesPlannedCandidateDrafting(unittest.TestCase):
    """Verify safe planned candidate generation/validation without mutating active catalogs."""

    def test_draft_planned_candidate_batch_validates_all_kinds_without_mutating_catalogs(
        self,
    ) -> None:
        """Drafting local/cloud models, skills, and tools keeps active catalogs untouched."""
        before_hashes = _catalog_sha256_snapshot()
        candidates = [
            {
                "preset_id": "local_ollama_model",
                "user_inputs": {
                    "model_id": "local_ollama_qwen3_8b_candidate",
                    "upstream_model": "qwen3:8b",
                    "endpoint_url": "http://localhost:11434/v1",
                    "delegation_tier": "routine_local",
                    "description": "Fast local Ollama candidate slot for routine microsteps.",
                },
            },
            {
                "preset_id": "cloud_routed_model",
                "user_inputs": {
                    "model_id": "cloud_nim_candidate_slot",
                    "endpoint_url": "https://integrate.api.nvidia.com/v1",
                    "upstream_model": "meta/llama-3.3-70b-instruct",
                    "secret_adapter_id": "bitwarden",
                    "secret_scope": "workspace",
                    "secret_key_name": "nvidia_nim_api_key",
                    "description": "Direct cloud OpenAI-compatible candidate slot via Bitwarden.",
                },
            },
            {
                "preset_id": "scoped_inline_skill",
                "user_inputs": {
                    "skill_id": "release-notes-draft-candidate",
                    "description": "Draft concise affirmative release notes for merged slices.",
                    "purpose": "Summarize verified slice commits into one concise release card.",
                    "exit_condition": "Output validates cleanly against step_decision.json.",
                    "steps": ["release_notes"],
                },
            },
            {
                "preset_id": "reusable_cli_or_mcp_tool",
                "user_inputs": {
                    "tool_id": "mcp-docs-index-candidate",
                    "category": "documentation",
                    "adapter_type": "mcp_server",
                    "mcp_server": "docs_index_mcp",
                    "install_hint": "Configure docs_index_mcp in local MCP server settings.",
                    "description": "Read-only documentation index server for structured lookup.",
                },
            },
        ]

        report = draft_planned_candidate_batch(candidates, submitted_by="contributor")
        self.assertEqual(report["status"], "validated", report["errors"])
        self.assertEqual(report["target_status"], "planned")
        self.assertIs(report["catalogs_mutated"], False)
        self.assertEqual(report["validated_count"], 4)
        self.assertEqual(report["blocked_count"], 0)
        for item in report["results"]:
            self.assertEqual(item["record"]["target_status"], "planned")
            self.assertEqual(item["record"]["entry_payload"]["status"], "planned")

        # Confirm zero files under catalogs/ changed on disk.
        self.assertEqual(_catalog_sha256_snapshot(), before_hashes)

    def test_draft_planned_candidate_batch_blocks_active_status_raw_secrets_and_duplicates(
        self,
    ) -> None:
        """Candidate staging blocks active promotion, raw API keys, and duplicate IDs cleanly."""
        before_hashes = _catalog_sha256_snapshot()
        raw_groq_key = "".join(["gsk_", "X" * 28])
        blocked = draft_planned_candidate_batch(
            [
                {
                    "preset_id": "local_ollama_model",
                    "target_status": "active",
                    "user_inputs": {
                        "model_id": "local_active_attempt",
                        "upstream_model": "qwen3:8b",
                        "description": "Attempted active status during planned staging.",
                    },
                },
                {
                    "preset_id": "cloud_routed_model",
                    "user_inputs": {
                        "model_id": "cloud_raw_secret_attempt",
                        "endpoint_url": "https://api.groq.com/openai/v1",
                        "secret_adapter_id": "local_env",
                        "secret_scope": "workspace",
                        "secret_key_name": raw_groq_key,
                        "description": "Attempted raw secret in candidate form.",
                    },
                },
                {
                    "preset_id": "local_ollama_model",
                    "user_inputs": {
                        "model_id": "local_dup_candidate",
                        "upstream_model": "qwen2.5:14b",
                        "description": "First local candidate entry.",
                    },
                },
                {
                    "preset_id": "local_ollama_model",
                    "user_inputs": {
                        "model_id": "local_dup_candidate",
                        "upstream_model": "qwen2.5:14b",
                        "description": "Duplicate local candidate entry.",
                    },
                },
            ]
        )
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["validated_count"], 1)
        self.assertEqual(blocked["blocked_count"], 3)
        self.assertNotIn(raw_groq_key, repr(blocked))
        joined = " | ".join(blocked["errors"])
        self.assertIn("target_status='planned'", joined)
        self.assertIn(REDACTED_SECRET_PLACEHOLDER, joined)
        self.assertIn("duplicate staged entry 'local_dup_candidate'", joined)
        self.assertEqual(_catalog_sha256_snapshot(), before_hashes)

    def test_boundaries_complexity_and_static_security_invariants_hold(self) -> None:
        """Projection purity, adapter isolation, complexity cap, and security scan pass cleanly."""
        py_files = sorted([*Path("src/mprovenAI").rglob("*.py"), *Path("adapters").rglob("*.py")])
        self.assertEqual(module_boundary_check(), [])
        self.assertEqual(complexity_cap_check(py_files, max_complexity=10), [])
        self.assertEqual(static_security_scan(py_files), [])


if __name__ == "__main__":
    unittest.main()
