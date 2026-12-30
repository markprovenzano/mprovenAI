"""Unit tests for Milestone 5 Slice 5.6: generic transport adapter, skills/ removal, and docs."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib import error as urllib_error

from adapters import (
    OPENAI_COMPATIBLE_ADAPTER_TYPES,
    REDACTED_SECRET_PLACEHOLDER,
    AdapterTransportError,
    GenericCatalogModelAdapter,
    HttpTransportResponse,
    ModelAdapter,
    ModelInvocationResponse,
    SecretResolver,
    SecretResolverRegistry,
    SecretValue,
    build_fallback_step_handler,
    build_model_request_from_catalog,
    build_step_handler_from_adapter,
    classify_http_status_error,
    expand_catalog_fallback_chain,
    is_valid_http_endpoint,
    parse_secret_ref,
    urllib_http_transport,
)

from mprovenAI.harness.catalog_hygiene import iter_catalog_source_files, load_catalog_payload
from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    model_activation_check,
    module_boundary_check,
    scan_text_for_secrets,
    static_security_scan,
)
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.harness import load_state, run_loop, run_step
from mprovenAI.harness.reflect_readme import (
    STATUS_END_MARKER,
    STATUS_START_MARKER,
    apply_reflection,
)
from mprovenAI.harness.routing import apply_usage_snapshot_update, route_from_catalogs
from mprovenAI.harness.run_gates import check_catalog_integrity, check_skill_contracts
from mprovenAI.harness.runtime_policy import (
    RL_TRAJECTORY_SCHEMA_PATH,
    ROADBLOCK_SCHEMA_PATH,
    apply_retry_pacing,
    build_plain_english_guidance,
    resolve_pacing_mode,
    resolve_usage_update_policy,
)
from mprovenAI.harness.skills import (
    SKILLS_CATALOG_PATH,
    find_uncataloged_skill_files,
    load_skill_summary,
    load_skills_catalog_with_errors,
    resolve_skill_entry,
    resolve_skill_path,
    validate_inline_skill_entry,
)
from mprovenAI.harness.validate import (
    STEP_DECISION_SCHEMA_PATH,
    build_step_decision,
    load_schema,
    validate_payload,
)


class _TestSecretResolver:
    """In-memory SecretResolver stub enforcing adapter_id and environment matching."""

    def __init__(
        self,
        adapter_id: str,
        secrets: Mapping[str, str],
        *,
        allowed_environments: set[str] | None = None,
    ) -> None:
        self._adapter_id = adapter_id
        self._secrets = dict(secrets)
        self._allowed = set(allowed_environments or {"local"})
        self.resolved_refs: list[str] = []

    @property
    def adapter_id(self) -> str:
        return self._adapter_id

    def supports_environment(self, environment: str) -> bool:
        return environment in self._allowed

    def resolve(self, secret_ref: str, *, environment: str = "local") -> SecretValue:
        parsed = parse_secret_ref(secret_ref)
        if parsed.adapter_id != self._adapter_id:
            raise ValueError(f"mismatched secret adapter: {parsed.adapter_id}")
        if not self.supports_environment(environment):
            raise PermissionError(f"environment {environment!r} unsupported")
        self.resolved_refs.append(secret_ref)
        return SecretValue(self._secrets[secret_ref], ref=secret_ref)


class _FakeUrllibResponse:
    """Minimal context-manager stand-in for ``urllib.request.urlopen``."""

    def __init__(self, payload: str, status: int = 200) -> None:
        self._payload = payload.encode("utf-8")
        self.status = status
        self.headers = {"Content-Type": "application/json"}

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> _FakeUrllibResponse:
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        return None


class TestGenericCatalogTransportAdapter(unittest.TestCase):
    """Verify catalog-driven GenericCatalogModelAdapter behavior with zero hardcoded models."""

    def test_generic_adapter_executes_arbitrary_catalog_slots_and_pricing_end_to_end(self) -> None:
        """Adapter builds URLs, headers, payloads, costs, and deltas strictly from catalog data."""
        captured: list[dict[str, Any]] = []
        synthetic_key = "".join(["sk-proj-", "M" * 24])
        secret_ref = "secret://openbao/workspace/custom_api_key"
        resolver = _TestSecretResolver("openbao", {secret_ref: synthetic_key})

        def fake_transport(
            url: str,
            headers: Mapping[str, str],
            body: bytes,
            timeout_seconds: int,
        ) -> HttpTransportResponse:
            captured.append(
                {
                    "url": url,
                    "headers": dict(headers),
                    "body": json.loads(body.decode("utf-8")),
                    "timeout": timeout_seconds,
                }
            )
            delta = build_step_decision(
                phase_delta="INIT_COMPLETE",
                handoff_summary="Outcome: completed via catalog transport adapter.",
                decision_status="proceed",
            )
            fenced = f"```json\n{json.dumps(delta)}\n```"
            envelope = {
                "choices": [{"message": {"content": fenced}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
            }
            return HttpTransportResponse(
                status_code=200,
                body=json.dumps(envelope),
                headers={"Content-Type": "application/json"},
                latency_ms=42,
            )

        adapter = GenericCatalogModelAdapter.for_openai_compatible_family(
            http_transport=fake_transport
        )
        self.assertIsInstance(adapter, ModelAdapter)
        self.assertEqual(adapter.adapter_type, "openai_compatible")
        self.assertEqual(adapter.supported_adapter_types, OPENAI_COMPATIBLE_ADAPTER_TYPES)

        custom_slot: dict[str, Any] = {
            "model_id": "synthetic_routed_slot",
            "adapter_type": "litellm",
            "endpoint_url": "https://gateway.example.internal/v1",
            "upstream_model": "org/selectable-model-v2",
            "api_path": "/chat/completions",
            "auth_header": "Authorization",
            "auth_scheme": "Bearer",
            "secret_ref": secret_ref,
            "temperature": 0.2,
            "top_p": 0.9,
            "max_output_tokens": 2048,
            "timeout_seconds": 45,
            "stop_sequences": ["<END>"],
            "cost_per_1m_input": 2.0,
            "cost_per_1m_output": 6.0,
        }
        self.assertEqual(adapter.check_readiness(custom_slot, secret_resolver=resolver), [])

        step_schema = load_schema(STEP_DECISION_SCHEMA_PATH)
        responses: list[ModelInvocationResponse] = []
        handler = build_step_handler_from_adapter(
            adapter,
            custom_slot,
            secret_resolver=resolver,
            output_schema=step_schema,
            on_response=responses.append,
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger_path = Path(tmp_dir) / "current.json"
            result = run_step(ledger_path=ledger_path, handler=handler)
            self.assertEqual(result["status"], "committed")
            self.assertEqual(load_state(ledger_path)["phase"], "INIT_COMPLETE")
            ledger_text = ledger_path.read_text(encoding="utf-8")
            self.assertNotIn(synthetic_key, ledger_text)
            self.assertEqual(scan_text_for_secrets(ledger_text), [])

        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["url"], "https://gateway.example.internal/v1/chat/completions")
        self.assertEqual(captured[0]["headers"]["Authorization"], f"Bearer {synthetic_key}")
        self.assertEqual(captured[0]["body"]["model"], "org/selectable-model-v2")
        self.assertEqual(captured[0]["body"]["temperature"], 0.2)
        self.assertEqual(captured[0]["body"]["top_p"], 0.9)
        self.assertEqual(captured[0]["body"]["max_tokens"], 2048)
        self.assertEqual(captured[0]["body"]["stop"], ["<END>"])
        self.assertEqual(captured[0]["body"]["response_format"]["type"], "json_schema")
        self.assertEqual(captured[0]["timeout"], 45)
        self.assertEqual(resolver.resolved_refs, [secret_ref])

        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0].model_id, "synthetic_routed_slot")
        self.assertEqual(responses[0].input_tokens, 1000)
        self.assertEqual(responses[0].output_tokens, 500)
        self.assertEqual(responses[0].latency_ms, 42)
        self.assertAlmostEqual(responses[0].estimated_cost_usd, 0.005, places=6)

    def test_catalog_models_entries_drive_local_and_native_ollama_response_shapes(self) -> None:
        """Real catalogs/models.json slots build valid requests and parse native response shapes."""
        models_data, _err = load_catalog_payload(Path("catalogs/models.json"))
        assert models_data is not None
        by_id = {entry["model_id"]: entry for entry in models_data["models"]}
        self.assertIn("local_ollama_qwen3_8_27b", by_id)
        self.assertIn("local_vllm_high_throughput", by_id)

        native_delta = build_step_decision(
            phase_delta="INIT_COMPLETE",
            handoff_summary="Outcome: local runtime advance complete.",
        )

        def native_transport(
            _url: str,
            _headers: Mapping[str, str],
            _body: bytes,
            _timeout: int,
        ) -> HttpTransportResponse:
            return HttpTransportResponse(
                status_code=200,
                body=json.dumps(
                    {
                        "message": {"content": json.dumps(native_delta)},
                        "prompt_eval_count": 120,
                        "eval_count": 45,
                    }
                ),
                headers={},
                latency_ms=18,
            )

        adapter = GenericCatalogModelAdapter.for_openai_compatible_family(
            http_transport=native_transport
        )
        local_slot = by_id["local_ollama_qwen3_8_27b"]
        self.assertEqual(adapter.check_readiness(local_slot), [])

        req = build_model_request_from_catalog(
            local_slot,
            {"phase": "INIT"},
            upstream_model_override="user-selected-local-weights:latest",
        )
        self.assertEqual(req.effective_model_name, "user-selected-local-weights:latest")
        self.assertEqual(
            adapter.build_request_url(req),
            "http://localhost:11434/v1/chat/completions",
        )
        resp = adapter.invoke(req)
        self.assertEqual(resp.delta["phase_delta"], "INIT_COMPLETE")
        self.assertEqual(resp.input_tokens, 120)
        self.assertEqual(resp.output_tokens, 45)
        self.assertEqual(resp.estimated_cost_usd, 0.0)

        # Fallback to model_id when upstream_model is omitted, and avoid duplicate api_path suffix.
        vllm_req = build_model_request_from_catalog(
            by_id["local_vllm_high_throughput"],
            {"phase": "INIT"},
            endpoint_url_override="http://localhost:8000/v1/chat/completions",
        )
        self.assertEqual(vllm_req.effective_model_name, "local_vllm_high_throughput")
        self.assertEqual(
            adapter.build_request_url(vllm_req),
            "http://localhost:8000/v1/chat/completions",
        )

    def test_readiness_error_handling_redaction_and_urllib_transport(self) -> None:
        """Invalid URLs, mismatched adapters/secrets, HTTP errors, and bad JSON fail cleanly."""
        self.assertTrue(is_valid_http_endpoint("https://example.org/v1"))
        self.assertFalse(is_valid_http_endpoint("file:///etc/passwd"))
        self.assertFalse(is_valid_http_endpoint(""))

        synthetic_secret = "".join(["sk-proj-", "R" * 24])
        secret_ref = "secret://openbao/workspace/key"
        wrong_resolver = _TestSecretResolver("os_keyring", {secret_ref: synthetic_secret})
        limited_resolver = _TestSecretResolver(
            "openbao",
            {secret_ref: synthetic_secret},
            allowed_environments={"local"},
        )

        adapter = GenericCatalogModelAdapter(adapter_type="openai_compatible")
        issues = adapter.check_readiness(
            {
                "model_id": "bad_slot",
                "adapter_type": "anthropic_native",
                "endpoint_url": "ftp://invalid.local",
                "secret_ref": secret_ref,
            },
            secret_resolver=wrong_resolver,
        )
        joined = " | ".join(issues)
        self.assertIn("outside supported", joined)
        self.assertIn("endpoint_url", joined)
        self.assertIn("differs from secret_ref adapter", joined)

        env_issues = adapter.check_readiness(
            {
                "model_id": "env_slot",
                "adapter_type": "openai_compatible",
                "endpoint_url": "https://api.example.org/v1",
                "secret_ref": secret_ref,
            },
            secret_resolver=limited_resolver,
            environment="cloud_computer",
        )
        self.assertTrue(any("excludes environment" in item for item in env_issues))

        # Non-2xx response redacts leaked tokens in the raised RuntimeError.
        failing_adapter = GenericCatalogModelAdapter(
            adapter_type="openai_compatible",
            http_transport=lambda _u, _h, _b, _t: HttpTransportResponse(
                status_code=502,
                body=f"upstream failed with Bearer {synthetic_secret}",
                headers={},
                latency_ms=10,
            ),
        )
        req = build_model_request_from_catalog(
            {
                "model_id": "slot_fail",
                "adapter_type": "openai_compatible",
                "endpoint_url": "https://api.example.org/v1",
            },
            {"phase": "INIT"},
        )
        with self.assertRaises(RuntimeError) as err_ctx:
            failing_adapter.invoke(req)
        self.assertNotIn(synthetic_secret, str(err_ctx.exception))
        self.assertIn(REDACTED_SECRET_PLACEHOLDER, str(err_ctx.exception))

        # Malformed JSON response raises ValueError cleanly.
        with self.assertRaises(ValueError):
            adapter.parse_response_body("{broken json")
        with self.assertRaises(ValueError):
            adapter.parse_response_body(json.dumps({"choices": [{"message": {"content": "[]"}}]}))

        # urllib_http_transport rejects non-HTTP schemes and handles OK + HTTPError cleanly.
        with self.assertRaises(ValueError):
            urllib_http_transport("file:///tmp/x", {}, b"{}", 5)

        with patch(
            "adapters.transport.urllib_request.urlopen",
            return_value=_FakeUrllibResponse('{"ok": true}', status=200),
        ):
            ok_resp = urllib_http_transport(
                "https://api.example.org/v1/chat/completions",
                {"Content-Type": "application/json"},
                b"{}",
                10,
            )
            self.assertEqual(ok_resp.status_code, 200)
            self.assertEqual(ok_resp.body, '{"ok": true}')

        http_err = urllib_error.HTTPError(
            url="https://api.example.org/v1/chat/completions",
            code=429,
            msg="Too Many Requests",
            hdrs={},  # type: ignore[arg-type]
            fp=io.BytesIO(b"rate limit exceeded"),
        )
        with patch("adapters.transport.urllib_request.urlopen", side_effect=http_err):
            err_resp = urllib_http_transport(
                "https://api.example.org/v1/chat/completions",
                {"Content-Type": "application/json"},
                b"{}",
                10,
            )
            self.assertEqual(err_resp.status_code, 429)
            self.assertEqual(err_resp.body, "rate limit exceeded")


class TestSkillsRemovalAndDocumentationAlignment(unittest.TestCase):
    """Verify complete skills/ retirement, README/reflect_readme, AGENTS.md, and roadmap."""

    def test_skills_directory_is_completely_retired_into_skills_catalog(self) -> None:
        """skills/ directory is absent and every skill contract validates inline in skills.json."""
        self.assertFalse(Path("skills").exists())
        self.assertFalse(Path("skills/init-microstep.md").exists())
        self.assertEqual(find_uncataloged_skill_files(), [])
        self.assertFalse(check_skill_contracts())

        entries, load_errors = load_skills_catalog_with_errors(SKILLS_CATALOG_PATH)
        self.assertEqual(load_errors, [])
        self.assertTrue(entries)
        for entry in entries:
            self.assertIsNone(entry["file_path"], entry["skill_id"])
            self.assertEqual(validate_inline_skill_entry(entry), [], entry["skill_id"])

        init_entry = resolve_skill_entry("init-microstep", SKILLS_CATALOG_PATH)
        self.assertTrue(init_entry["output_contract"])
        self.assertEqual(init_entry["output_schema"], "catalogs/schemas/step_decision.json")
        self.assertIn("init-microstep (v1.0.0):", load_skill_summary("init-microstep"))
        with self.assertRaises(FileNotFoundError):
            resolve_skill_path("init-microstep", SKILLS_CATALOG_PATH)

        # Inline output_schema validation catches nonexistent schema paths deterministically.
        missing_schema_entry = {**init_entry, "output_schema": "catalogs/schemas/nonexistent.json"}
        self.assertTrue(
            any(
                "output schema missing" in err
                for err in validate_inline_skill_entry(missing_schema_entry)
            )
        )

        # catalogs/gates/ omits retired skills/*.md scopes.
        gates_sources = iter_catalog_source_files(Path("catalogs/gates.json"))
        self.assertTrue(gates_sources)
        gates_text = "\n".join(src.read_text(encoding="utf-8") for src in gates_sources)
        self.assertNotIn("skills/*.md", gates_text)

    def test_readme_reflect_marker_preservation_and_agents_alignment(self) -> None:
        """README.md and AGENTS.md pass framing/drift checks and reflect_readme preserves prose."""
        readme_text = Path("README.md").read_text(encoding="utf-8")
        self.assertEqual(negative_framing_detector(readme_text), [])
        self.assertEqual(stateful_drift_detector(readme_text), [])
        for required_marker in (
            STATUS_START_MARKER,
            STATUS_END_MARKER,
            "RL-capable",
            "ledger/current.json",
            "adapters/",
            "catalogs/roadmap.json",
            ".venv",
            "mprovenAI.harness.run_gates",
        ):
            self.assertIn(required_marker, readme_text)

        # Running reflect_readme against a copy of README.md updates status in-place cleanly.
        gates_data, gates_err = load_catalog_payload(Path("catalogs/gates.json"))
        self.assertIsNone(gates_err)
        assert gates_data is not None
        active_gate_count = sum(
            1 for item in gates_data["gates"] if item.get("status", "active") == "active"
        )
        expected_active_label = f": {active_gate_count} active"
        with tempfile.TemporaryDirectory() as tmp_dir:
            copy_readme = Path(tmp_dir) / "README.md"
            copy_readme.write_text(
                readme_text.replace(expected_active_label, ": 0 active"),
                encoding="utf-8",
            )
            self.assertTrue(
                apply_reflection("catalogs/gates.json", str(copy_readme), "reflect_status")
            )
            refreshed = copy_readme.read_text(encoding="utf-8")
            self.assertIn("## Architectural Direction", refreshed)
            self.assertIn(expected_active_label, refreshed)
            self.assertNotIn(": 0 active", refreshed)

        agents_text = Path("AGENTS.md").read_text(encoding="utf-8")
        self.assertEqual(negative_framing_detector(agents_text), [])
        self.assertEqual(stateful_drift_detector(agents_text), [])
        self.assertIn("catalogs/skills.json", agents_text)
        self.assertIn("catalogs/roadmap.json", agents_text)
        self.assertIn("adapters/", agents_text)
        self.assertIn("RL", agents_text)
        self.assertNotIn("skills/init-microstep.md", agents_text)

    def test_roadmap_catalog_gates_and_boundary_checks_pass_for_slice_5_6(self) -> None:
        """Completed archive holds 5.5-5.8 and claim verification stays planned."""
        roadmap = json.loads(Path("catalogs/roadmap.json").read_text(encoding="utf-8"))
        schema = load_schema(Path("catalogs/schemas/roadmap.json"))
        self.assertEqual(validate_payload(roadmap, schema), [])

        completed, completed_err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        self.assertIsNone(completed_err)
        assert completed is not None
        completed_schema = load_schema(Path("catalogs/schemas/roadmap_completed.json"))
        self.assertEqual(validate_payload(completed, completed_schema), [])

        completed_by_id = {entry["slice_id"]: entry for entry in completed["completed_slices"]}
        forward_by_id = {entry["slice_id"]: entry for entry in roadmap["slices"]}
        self.assertEqual(completed_by_id["5.5"]["status"], "completed")
        self.assertEqual(completed_by_id["5.5"]["pr_ref"], "#61")
        self.assertEqual(completed_by_id["5.6"]["status"], "completed")
        self.assertEqual(completed_by_id["5.6"]["pr_ref"], "#62")
        self.assertEqual(completed_by_id["5.7"]["status"], "completed")
        self.assertEqual(completed_by_id["5.7"]["pr_ref"], "#63")
        self.assertIn("Selectable Loop Topologies", completed_by_id["5.7"]["title"])
        self.assertEqual(completed_by_id["5.8"]["status"], "completed")
        self.assertEqual(completed_by_id["5.8"]["pr_ref"], "#64")
        self.assertIn("Onboarding", completed_by_id["5.8"]["title"])
        self.assertIn("Labeling", completed_by_id["5.8"]["title"])
        claim = completed_by_id["claim-vs-execution-verification"]
        self.assertEqual(claim["status"], "completed")
        self.assertEqual(claim["pr_ref"], "#115")
        self.assertIn("Claim-vs.-Execution", claim["title"])
        self.assertIn("Hallucination", claim["title"])
        quota = completed_by_id["adaptive-quota-and-concurrency-governor"]
        self.assertEqual(quota["status"], "completed")
        self.assertEqual(quota["pr_ref"], "#116")
        self.assertNotIn("golden-eval-benchmark-suite", forward_by_id)
        golden = completed_by_id["golden-eval-benchmark-suite"]
        self.assertEqual(golden["status"], "completed")
        self.assertEqual(golden["pr_ref"], "#118")

        self.assertFalse(check_catalog_integrity())
        self.assertEqual(model_activation_check(Path(".")), [])
        self.assertEqual(module_boundary_check(Path(".")), [])
        adapter_files = sorted(Path("adapters").rglob("*.py"))
        self.assertEqual(complexity_cap_check(adapter_files, max_complexity=10), [])
        self.assertEqual(static_security_scan(adapter_files), [])


class TestCatalogFallbackOfflineResilienceAndSecretRegistry(unittest.TestCase):
    """Verify catalog fallback chains, offline/quota resilience, guidance, and secret registry."""

    def test_fallback_step_handler_walks_catalog_chain_on_offline_and_quota_errors(self) -> None:
        """Offline or 429 primary slot falls back dynamically to cataloged healthy slot."""
        models_data, _err = load_catalog_payload(Path("catalogs/models.json"))
        assert models_data is not None
        secrets_data = json.loads(Path("catalogs/secrets.json").read_text(encoding="utf-8"))
        models = models_data["models"]
        by_id = {entry["model_id"]: entry for entry in models}

        expanded = expand_catalog_fallback_chain(["local_vllm_high_throughput"], by_id)
        self.assertEqual(
            expanded,
            [
                "local_vllm_high_throughput",
                "local_ollama_qwen3_8_27b",
                "coordination_routed_default",
            ],
        )

        synthetic_key = "".join(["sk-proj-", "K" * 24])
        secret_ref = "secret://openbao/workspace/litellm_api_key"
        openbao_resolver = _TestSecretResolver(
            "openbao",
            {secret_ref: synthetic_key},
            allowed_environments={"local", "cloud_computer"},
        )
        registry = SecretResolverRegistry([openbao_resolver], secrets_catalog=secrets_data)
        self.assertIsInstance(registry, SecretResolver)

        # Configure routed fallback slot with a gateway URL via override (zero hardcoded models).
        routed_models = [
            {**entry, "endpoint_url": "https://gateway.example.internal/v1"}
            if entry["model_id"] == "coordination_routed_default"
            else dict(entry)
            for entry in models
        ]

        def flaky_transport(
            url: str,
            _headers: Mapping[str, str],
            _body: bytes,
            _timeout: int,
        ) -> HttpTransportResponse:
            if "localhost:8000" in url:
                raise ConnectionRefusedError("vllm offline")
            if "localhost:11434" in url:
                return HttpTransportResponse(
                    status_code=429,
                    body="rate limit exceeded",
                    headers={},
                    latency_ms=5,
                )
            delta = build_step_decision(
                phase_delta="INIT_COMPLETE",
                handoff_summary="Outcome: completed via catalog fallback slot.",
            )
            return HttpTransportResponse(
                status_code=200,
                body=json.dumps({"choices": [{"message": {"content": json.dumps(delta)}}]}),
                headers={},
                latency_ms=25,
            )

        adapter = GenericCatalogModelAdapter.for_openai_compatible_family(
            http_transport=flaky_transport
        )
        attempts: list[dict[str, Any]] = []
        responses: list[ModelInvocationResponse] = []
        handler = build_fallback_step_handler(
            routed_models,
            ["local_vllm_high_throughput"],
            adapter,
            secret_resolver=registry,
            on_attempt=attempts.append,
            on_response=responses.append,
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger_path = Path(tmp_dir) / "current.json"
            result = run_step(ledger_path=ledger_path, handler=handler)
            self.assertEqual(result["status"], "committed")
            self.assertEqual(load_state(ledger_path)["phase"], "INIT_COMPLETE")
            self.assertNotIn(synthetic_key, ledger_path.read_text(encoding="utf-8"))

        self.assertEqual(
            [item["model_id"] for item in attempts],
            [
                "local_vllm_high_throughput",
                "local_ollama_qwen3_8_27b",
                "coordination_routed_default",
            ],
        )
        self.assertEqual(attempts[0]["failure_id"], "endpoint_unreachable")
        self.assertEqual(attempts[1]["failure_id"], "rate_limit_exceeded")
        self.assertEqual(attempts[2]["status"], "succeeded")
        self.assertEqual(responses[0].model_id, "coordination_routed_default")

    def test_all_offline_and_quota_exhausted_paths_emit_roadblocks_trajectories_and_guidance(
        self,
    ) -> None:
        """Exhausted fallback chains retry via resilience.json and emit plain-English guidance."""
        loaded_models, _err = load_catalog_payload(Path("catalogs/models.json"))
        assert loaded_models is not None
        models = loaded_models["models"]
        rb_schema = load_schema(ROADBLOCK_SCHEMA_PATH)
        traj_schema = load_schema(RL_TRAJECTORY_SCHEMA_PATH)

        # 1. Every local slot offline -> model_fallback_escalation retries, then blocks cleanly.
        offline_adapter = GenericCatalogModelAdapter.for_openai_compatible_family(
            http_transport=lambda _u, _h, _b, _t: (_ for _ in ()).throw(
                ConnectionRefusedError("connection refused")
            )
        )
        offline_handler = build_fallback_step_handler(
            models,
            ["local_ollama_qwen3_8_27b"],
            offline_adapter,
        )
        captured_rb: list[dict[str, Any]] = []
        captured_traj: list[dict[str, Any]] = []
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger_path = Path(tmp_dir) / "offline_ledger.json"
            res = run_step(
                ledger_path=ledger_path,
                skill_names=(),
                handler=offline_handler,
                roadblock_callback=lambda rec: captured_rb.append(dict(rec)),
                telemetry_callback=lambda ev: captured_traj.append(dict(ev)),
            )
            self.assertEqual(res["status"], "blocked")
            self.assertFalse(ledger_path.exists())
            self.assertEqual(res["resilience_policy_id"], "model_fallback_escalation")
            self.assertEqual(res["attempts"], 4)
            self.assertEqual(res["backoff_schedule_ms"], [500, 1000, 2000])
            self.assertIn("endpoint_unreachable", res["failure_ids"])
            self.assertIn("local_ollama_qwen3_8_27b", res["attempted_models"])
            self.assertIn("user_guidance", res)
            self.assertEqual(negative_framing_detector(res["user_guidance"]), [])
            self.assertTrue(captured_rb)
            self.assertEqual(validate_payload(captured_rb[-1], rb_schema), [])
            self.assertTrue(captured_traj)
            self.assertEqual(validate_payload(captured_traj[-1], traj_schema), [])
            self.assertEqual(captured_traj[-1]["status"], "blocked")

        # 2. HTTP 429 quota exhausted -> classifies rate_limit_exceeded with quota guidance.
        quota_adapter = GenericCatalogModelAdapter.for_openai_compatible_family(
            http_transport=lambda _u, _h, _b, _t: HttpTransportResponse(
                status_code=429,
                body="quota exceeded",
                headers={},
                latency_ms=4,
            )
        )
        quota_handler = build_fallback_step_handler(
            models,
            ["local_ollama_qwen3_8_27b"],
            quota_adapter,
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            quota_res = run_step(
                ledger_path=Path(tmp_dir) / "quota.json",
                skill_names=(),
                handler=quota_handler,
            )
            self.assertEqual(quota_res["status"], "blocked")
            self.assertIn("rate_limit_exceeded", quota_res["failure_ids"])
            self.assertIn("quota", quota_res["user_guidance"].lower())
            self.assertEqual(negative_framing_detector(quota_res["user_guidance"]), [])

        # 3. Classify HTTP 408/504 timeout, 401 auth, and urllib URLError/TimeoutError cleanly.
        self.assertEqual(
            classify_http_status_error(504, model_id="m1", safe_detail="timeout").failure_id,
            "provider_timeout",
        )
        auth_err = classify_http_status_error(401, model_id="m1", safe_detail="unauthorized")
        self.assertFalse(auth_err.retryable)
        self.assertIn("secret://", auth_err.plain_english_guidance)

        with (
            patch(
                "adapters.transport.urllib_request.urlopen",
                side_effect=urllib_error.URLError("connection refused"),
            ),
            self.assertRaises(AdapterTransportError) as url_err,
        ):
            urllib_http_transport("http://localhost:11434/v1/chat/completions", {}, b"{}", 5)
        self.assertEqual(url_err.exception.failure_id, "endpoint_unreachable")
        self.assertTrue(url_err.exception.retryable)

        with (
            patch(
                "adapters.transport.urllib_request.urlopen", side_effect=TimeoutError("timed out")
            ),
            self.assertRaises(AdapterTransportError) as timeout_err,
        ):
            urllib_http_transport("http://localhost:11434/v1/chat/completions", {}, b"{}", 5)
        self.assertEqual(timeout_err.exception.failure_id, "provider_timeout")
        self.assertTrue(timeout_err.exception.retryable)

    def test_routing_fallback_candidates_and_require_model_slot_offline_or_quota_block(
        self,
    ) -> None:
        """Routing exposes fallback_chain_candidates and require_model_slot surfaces guidance."""
        # Healthy planning simulation surfaces multi-option fallback_chain_candidates.
        healthy, err = route_from_catalogs(
            goal={"complexity": "standard", "context_tier_hint": "medium"},
            allowed_model_statuses=("active", "planned"),
        )
        self.assertIsNone(err)
        assert healthy is not None
        self.assertEqual(healthy["availability_status"], "available")
        self.assertIsNone(healthy["user_guidance"])
        self.assertIn("local_ollama_qwen3_8_27b", healthy["fallback_chain_candidates"])
        self.assertIn("local_vllm_high_throughput", healthy["fallback_chain_candidates"])

        loaded_models, _err = load_catalog_payload(Path("catalogs/models.json"))
        assert loaded_models is not None
        all_model_ids = [entry["model_id"] for entry in loaded_models["models"]]

        # Quota-exhausted usage snapshot blocks cleanly when require_model_slot=True.
        exhausted_usage = {
            "snapshot_at_utc": "2026-12-06T12:00:00Z",
            "scope": "workspace",
            "remaining_budget_usd": 0.0,
            "period_budget_usd": 50.0,
            "quota_headroom_ratio": 0.0,
            "models": [
                {"model_id": slot, "health_status": "rate_limited", "remaining_rpm": 0}
                for slot in all_model_ids
            ],
        }
        with tempfile.TemporaryDirectory() as tmp_dir:
            blocked_quota = run_step(
                ledger_path=Path(tmp_dir) / "req_quota.json",
                skill_names=(),
                goal={"complexity": "standard", "require_model_slot": True},
                usage_snapshot=exhausted_usage,
                allow_planned_models=True,
            )
            self.assertEqual(blocked_quota["status"], "blocked")
            self.assertIn("rate_limit_exceeded", blocked_quota["failure_ids"])
            self.assertIn("user_guidance", blocked_quota)
            self.assertIn("quota", blocked_quota["user_guidance"].lower())
            self.assertEqual(negative_framing_detector(blocked_quota["user_guidance"]), [])

        # Offline usage snapshot classifies offline_or_unhealthy -> model_unavailable.
        offline_usage = {
            "snapshot_at_utc": "2026-12-06T12:00:00Z",
            "scope": "workspace",
            "remaining_budget_usd": 50.0,
            "period_budget_usd": 50.0,
            "quota_headroom_ratio": 1.0,
            "models": [
                {"model_id": slot, "health_status": "unavailable"} for slot in all_model_ids
            ],
        }
        with tempfile.TemporaryDirectory() as tmp_dir:
            blocked_offline = run_step(
                ledger_path=Path(tmp_dir) / "req_offline.json",
                skill_names=(),
                usage_snapshot=offline_usage,
                allow_planned_models=True,
                require_model_slot=True,
            )
            self.assertEqual(blocked_offline["status"], "blocked")
            self.assertIn("model_unavailable", blocked_offline["failure_ids"])
            self.assertIn("offline", blocked_offline["user_guidance"].lower())
            self.assertEqual(negative_framing_detector(blocked_offline["user_guidance"]), [])

        # Plain-English guidance helper covers circuit-breaker and approval outcomes cleanly.
        cb_guidance = build_plain_english_guidance(
            stage_error="handler failed",
            circuit_breaker_tripped=True,
        )
        self.assertIn("Ledger", cb_guidance)
        self.assertEqual(negative_framing_detector(cb_guidance), [])

    def test_secret_resolver_registry_dispatches_multiple_catalog_backends_by_environment(
        self,
    ) -> None:
        """SecretResolverRegistry selects backends dynamically from catalogs/secrets.json."""
        secrets_data = json.loads(Path("catalogs/secrets.json").read_text(encoding="utf-8"))
        key_local = "".join(["sk-proj-", "L" * 24])
        key_vault = "".join(["sk-proj-", "V" * 24])
        ref_keyring = "secret://os_keyring/user/local_key"
        ref_openbao = "secret://openbao/workspace/vault_key"

        keyring = _TestSecretResolver(
            "os_keyring",
            {ref_keyring: key_local},
            allowed_environments={"local", "cloud_computer"},
        )
        openbao = _TestSecretResolver(
            "openbao",
            {ref_openbao: key_vault},
            allowed_environments={"local", "cloud_computer"},
        )
        registry = SecretResolverRegistry([keyring, openbao], secrets_catalog=secrets_data)
        self.assertEqual(registry.registered_adapter_ids, ("openbao", "os_keyring"))
        self.assertTrue(registry.supports_environment("local"))
        self.assertTrue(registry.supports_environment("cloud_computer"))

        # Both backends resolve cleanly in local environment; catalog blocks os_keyring in cloud.
        self.assertEqual(registry.resolve(ref_keyring, environment="local").reveal(), key_local)
        self.assertEqual(
            registry.resolve(ref_openbao, environment="cloud_computer").reveal(),
            key_vault,
        )
        self.assertIsNotNone(registry.check_secret_ref(ref_keyring, environment="cloud_computer"))
        with self.assertRaises(PermissionError):
            registry.resolve(ref_keyring, environment="cloud_computer")
        with self.assertRaises(PermissionError):
            registry.resolve("secret://bitwarden/user/unregistered_key", environment="local")

        # GenericCatalogModelAdapter check_readiness honors SecretResolverRegistry seamlessly.
        adapter = GenericCatalogModelAdapter.for_openai_compatible_family()
        slot = {
            "model_id": "routed_slot",
            "adapter_type": "litellm",
            "endpoint_url": "https://gateway.example.internal/v1",
            "secret_ref": ref_openbao,
        }
        self.assertEqual(
            adapter.check_readiness(slot, secret_resolver=registry, environment="cloud_computer"),
            [],
        )
        keyring_slot = {**slot, "secret_ref": ref_keyring}
        self.assertTrue(
            adapter.check_readiness(
                keyring_slot,
                secret_resolver=registry,
                environment="cloud_computer",
            )
        )


class TestComparativeRetryPacingAndLiveUsageUpdates(unittest.TestCase):
    """Compare catalog-driven retry pacing and live usage_snapshot modes with telemetry."""

    @staticmethod
    def _sample_usage_snapshot() -> dict[str, Any]:
        """Return a fresh schema-valid usage_snapshot fixture with two healthy local slots."""
        return {
            "snapshot_at_utc": "2026-12-06T20:00:00Z",
            "scope": "workspace",
            "remaining_budget_usd": 10.0,
            "period_budget_usd": 10.0,
            "quota_headroom_ratio": 1.0,
            "models": [
                {
                    "model_id": "local_vllm_high_throughput",
                    "health_status": "healthy",
                    "remaining_rpm": 5,
                    "remaining_tpm": 50000,
                    "remaining_daily_tokens": 200000,
                    "cooldown_until_utc": None,
                },
                {
                    "model_id": "local_ollama_qwen3_8_27b",
                    "health_status": "healthy",
                    "remaining_rpm": 10,
                    "remaining_tpm": 50000,
                    "remaining_daily_tokens": 200000,
                    "cooldown_until_utc": None,
                },
            ],
            "schema_maturity": "provisional",
        }

    @staticmethod
    def _make_flaky_retry_scenario() -> tuple[dict[str, int], GenericCatalogModelAdapter]:
        """Build a transport returning 429 on vLLM and 504 then 200 (with usage) on Ollama."""
        hits: dict[str, int] = {"vllm": 0, "ollama": 0}

        def transport(
            url: str,
            _headers: Mapping[str, str],
            _body: bytes,
            _timeout: int,
        ) -> HttpTransportResponse:
            if "localhost:8000" in url:
                hits["vllm"] += 1
                return HttpTransportResponse(
                    status_code=429,
                    body="rate limit exceeded",
                    headers={"Retry-After": "90"},
                    latency_ms=6,
                )
            hits["ollama"] += 1
            if hits["ollama"] == 1:
                return HttpTransportResponse(
                    status_code=504,
                    body="gateway timeout",
                    headers={},
                    latency_ms=12,
                )
            delta = build_step_decision(
                phase_delta="INIT_COMPLETE",
                handoff_summary="Outcome: completed via healthy fallback slot.",
            )
            return HttpTransportResponse(
                status_code=200,
                body=json.dumps(
                    {
                        "choices": [{"message": {"content": json.dumps(delta)}}],
                        "usage": {"prompt_tokens": 120, "completion_tokens": 45},
                    }
                ),
                headers={},
                latency_ms=18,
            )

        return hits, GenericCatalogModelAdapter.for_openai_compatible_family(
            http_transport=transport
        )

    def test_comparative_pacing_schedule_only_vs_sleep_enabled(self) -> None:
        """Compare non-blocking schedule_only against injectable sleep_fn in sleep_enabled mode."""
        loaded_models, _err = load_catalog_payload(Path("catalogs/models.json"))
        assert loaded_models is not None
        models = loaded_models["models"]
        rb_schema = load_schema(ROADBLOCK_SCHEMA_PATH)
        traj_schema = load_schema(RL_TRAJECTORY_SCHEMA_PATH)

        def always_offline(
            _url: str,
            _headers: Mapping[str, str],
            _body: bytes,
            _timeout: int,
        ) -> HttpTransportResponse:
            raise ConnectionRefusedError("offline endpoint")

        adapter = GenericCatalogModelAdapter.for_openai_compatible_family(
            http_transport=always_offline
        )

        schedule_sleeps: list[float] = []
        handler_a = build_fallback_step_handler(models, ["local_ollama_qwen3_8_27b"], adapter)
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger_a = Path(tmp_dir) / "schedule_only.json"
            res_a = run_step(
                ledger_path=ledger_a,
                skill_names=(),
                handler=handler_a,
                pacing_mode="schedule_only",
                sleep_fn=schedule_sleeps.append,
            )
            self.assertEqual(res_a["status"], "blocked")
            self.assertFalse(ledger_a.exists())

        enabled_sleeps: list[float] = []
        handler_b = build_fallback_step_handler(models, ["local_ollama_qwen3_8_27b"], adapter)
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger_b = Path(tmp_dir) / "sleep_enabled.json"
            res_b = run_step(
                ledger_path=ledger_b,
                skill_names=(),
                handler=handler_b,
                goal={"complexity": "standard", "pacing_mode": "sleep_enabled"},
                sleep_fn=enabled_sleeps.append,
            )
            self.assertEqual(res_b["status"], "blocked")
            self.assertFalse(ledger_b.exists())

        self.assertEqual(res_a["backoff_schedule_ms"], [500, 1000, 2000])
        self.assertEqual(res_b["backoff_schedule_ms"], [500, 1000, 2000])
        self.assertEqual(schedule_sleeps, [])
        self.assertEqual(res_a["sleep_applied_ms"], 0)
        self.assertEqual(enabled_sleeps, [0.5, 1.0, 2.0])
        self.assertEqual(res_b["sleep_applied_ms"], 3500)

        traj_a = res_a["telemetry_events"][-1]
        traj_b = res_b["telemetry_events"][-1]
        self.assertEqual(validate_payload(traj_a, traj_schema), [])
        self.assertEqual(validate_payload(traj_b, traj_schema), [])
        self.assertEqual((traj_a["pacing_mode"], traj_a["sleep_applied_ms"]), ("schedule_only", 0))
        self.assertEqual(
            (traj_b["pacing_mode"], traj_b["sleep_applied_ms"]), ("sleep_enabled", 3500)
        )
        self.assertEqual(traj_b["attempt_count"], 4)
        self.assertIn("local_ollama_qwen3_8_27b", traj_b["attempted_models"])

        rb_b = res_b["roadblock_record"]
        self.assertEqual(validate_payload(rb_b, rb_schema), [])
        self.assertEqual((rb_b["pacing_mode"], rb_b["attempt_count"]), ("sleep_enabled", 4))

    def test_pacing_mode_helpers_and_fail_closed_validation(self) -> None:
        """Verify resolve_pacing_mode, apply_retry_pacing, and fail-closed invalid pacing_mode."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            bad = run_step(
                ledger_path=Path(tmp_dir) / "bad_pacing.json",
                skill_names=(),
                pacing_mode="unsupported_mode",
            )
            self.assertEqual(bad["status"], "blocked")
            self.assertIn("pacing_mode", bad["reason"])

        self.assertEqual(
            resolve_pacing_mode({"pacing_mode": "sleep_enabled"}),
            ("sleep_enabled", None),
        )
        recorded_direct: list[float] = []
        self.assertEqual(
            apply_retry_pacing(250, pacing_mode="sleep_enabled", sleep_fn=recorded_direct.append),
            250,
        )
        self.assertEqual(recorded_direct, [0.25])
        self.assertEqual(
            apply_retry_pacing(250, pacing_mode="schedule_only", sleep_fn=recorded_direct.append),
            0,
        )

    def test_comparative_live_usage_snapshot_modes_and_token_telemetry(self) -> None:
        """Compare none, in_memory_retry, and propagate_to_caller usage_snapshot policies."""
        loaded_models, _err = load_catalog_payload(Path("catalogs/models.json"))
        assert loaded_models is not None
        models = loaded_models["models"]
        usage_schema = load_schema(Path("catalogs/schemas/usage_snapshot.json"))
        traj_schema = load_schema(RL_TRAJECTORY_SCHEMA_PATH)
        base_usage = self._sample_usage_snapshot()
        self.assertEqual(validate_payload(base_usage, usage_schema), [])

        results: dict[str, dict[str, Any]] = {}
        hits_by_mode: dict[str, dict[str, int]] = {}
        propagated_snapshots: list[dict[str, Any]] = []
        for mode in ("none", "in_memory_retry", "propagate_to_caller"):
            hits, adapter = self._make_flaky_retry_scenario()
            handler = build_fallback_step_handler(
                models,
                ["local_vllm_high_throughput", "local_ollama_qwen3_8_27b"],
                adapter,
            )
            callback = (
                (lambda snap: propagated_snapshots.append(dict(snap)))
                if mode == "propagate_to_caller"
                else None
            )
            with tempfile.TemporaryDirectory() as tmp_dir:
                results[mode] = run_step(
                    ledger_path=Path(tmp_dir) / f"{mode}.json",
                    skill_names=(),
                    handler=handler,
                    usage_snapshot=base_usage,
                    usage_update_mode=mode,
                    usage_snapshot_callback=callback,
                    allow_planned_models=True,
                )
            hits_by_mode[mode] = hits

        self.assertEqual(hits_by_mode["none"]["vllm"], 2)
        self.assertEqual(hits_by_mode["in_memory_retry"]["vllm"], 1)
        self.assertEqual(hits_by_mode["propagate_to_caller"]["vllm"], 1)
        self.assertEqual(results["none"]["usage_updates_applied"], 0)
        self.assertGreaterEqual(results["in_memory_retry"]["usage_updates_applied"], 2)
        self.assertGreaterEqual(results["propagate_to_caller"]["usage_updates_applied"], 2)

        self.assertEqual(base_usage["models"][0]["health_status"], "healthy")
        self.assertNotIn("updated_usage_snapshot", results["none"])
        self.assertNotIn("updated_usage_snapshot", results["in_memory_retry"])
        self.assertEqual(len(propagated_snapshots), 1)

        updated = results["propagate_to_caller"]["updated_usage_snapshot"]
        self.assertEqual(validate_payload(updated, usage_schema), [])
        by_slot = {entry["model_id"]: entry for entry in updated["models"]}
        self.assertEqual(by_slot["local_vllm_high_throughput"]["health_status"], "rate_limited")
        self.assertEqual(
            by_slot["local_vllm_high_throughput"]["cooldown_until_utc"],
            "2026-12-06T20:01:30Z",
        )
        self.assertEqual(by_slot["local_ollama_qwen3_8_27b"]["remaining_rpm"], 9)
        self.assertEqual(by_slot["local_ollama_qwen3_8_27b"]["remaining_tpm"], 50000 - 165)

        for mode, res in results.items():
            self.assertEqual(res["status"], "committed")
            self.assertEqual(
                res["token_usage"],
                {"input_tokens": 120, "output_tokens": 45, "total_tokens": 165},
            )
            traj = res["telemetry_events"][-1]
            self.assertEqual(validate_payload(traj, traj_schema), [])
            self.assertEqual((traj["input_tokens"], traj["output_tokens"]), (120, 45))
            self.assertEqual((traj["total_tokens"], traj["usage_update_mode"]), (165, mode))
            self.assertEqual(traj["attempt_count"], 2)

    def test_propagate_to_caller_carries_cooldown_across_run_loop_iterations(self) -> None:
        """Propagated usage_snapshot cooldowns skip rate-limited slots in subsequent iterations."""
        loaded_models, _err = load_catalog_payload(Path("catalogs/models.json"))
        assert loaded_models is not None
        models = loaded_models["models"]
        usage_schema = load_schema(Path("catalogs/schemas/usage_snapshot.json"))
        base_usage = self._sample_usage_snapshot()
        loop_hits: dict[str, int] = {"vllm": 0, "ollama": 0}
        step_counter = {"n": 0}

        def loop_transport(
            url: str,
            _headers: Mapping[str, str],
            _body: bytes,
            _timeout: int,
        ) -> HttpTransportResponse:
            if "localhost:8000" in url:
                loop_hits["vllm"] += 1
                return HttpTransportResponse(
                    status_code=429,
                    body="rate limit exceeded",
                    headers={"Retry-After": "120"},
                    latency_ms=3,
                )
            loop_hits["ollama"] += 1
            step_counter["n"] += 1
            next_phase = "STEP_ONE" if step_counter["n"] == 1 else "COMPLETE"
            delta = build_step_decision(
                phase_delta=next_phase,
                handoff_summary=f"Outcome: iteration {step_counter['n']} committed cleanly.",
            )
            return HttpTransportResponse(
                status_code=200,
                body=json.dumps(
                    {
                        "choices": [{"message": {"content": json.dumps(delta)}}],
                        "usage": {"prompt_tokens": 80, "completion_tokens": 20},
                    }
                ),
                headers={},
                latency_ms=10,
            )

        loop_adapter = GenericCatalogModelAdapter.for_openai_compatible_family(
            http_transport=loop_transport
        )
        loop_handler = build_fallback_step_handler(
            models,
            ["local_vllm_high_throughput", "local_ollama_qwen3_8_27b"],
            loop_adapter,
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            loop_res = run_loop(
                ledger_path=Path(tmp_dir) / "loop.json",
                skill_names=(),
                handler=loop_handler,
                usage_snapshot=base_usage,
                usage_update_mode="propagate_to_caller",
                allow_planned_models=True,
            )
            self.assertEqual(loop_res["status"], "completed")
            self.assertEqual(loop_res["iterations"], 2)
            self.assertEqual(loop_hits["vllm"], 1)
            self.assertEqual(loop_hits["ollama"], 2)
            self.assertIn("updated_usage_snapshot", loop_res)
            self.assertEqual(validate_payload(loop_res["updated_usage_snapshot"], usage_schema), [])

    def test_usage_update_helpers_retry_after_header_and_crash_safety(self) -> None:
        """Verify direct usage-update policies, Retry-After header parsing, and crash safety."""
        usage_schema = load_schema(Path("catalogs/schemas/usage_snapshot.json"))
        # 1. Timeout marks degraded when mark_degraded_on_timeout=True, unavailable when False.
        degraded, changed_deg = apply_usage_snapshot_update(
            None,
            model_id="slot_a",
            failure_id="provider_timeout",
            usage_update_policy={
                "mode": "in_memory_retry",
                "rate_limit_cooldown_seconds": 60,
                "offline_cooldown_seconds": 30,
                "mark_degraded_on_timeout": True,
            },
            now_utc="2026-12-06T12:00:00Z",
        )
        self.assertTrue(changed_deg)
        assert degraded is not None
        self.assertEqual(validate_payload(degraded, usage_schema), [])
        self.assertEqual(degraded["models"][0]["health_status"], "degraded")

        unavail, changed_unavail = apply_usage_snapshot_update(
            degraded,
            model_id="slot_a",
            failure_id="provider_timeout",
            usage_update_policy={
                "mode": "in_memory_retry",
                "rate_limit_cooldown_seconds": 60,
                "offline_cooldown_seconds": 30,
                "mark_degraded_on_timeout": False,
            },
            now_utc="2026-12-06T12:00:00Z",
        )
        self.assertTrue(changed_unavail)
        assert unavail is not None
        self.assertEqual(unavail["models"][0]["health_status"], "unavailable")
        self.assertEqual(unavail["models"][0]["cooldown_until_utc"], "2026-12-06T12:00:30Z")

        # 2. Invalid usage_update_mode fails closed cleanly.
        policy_bad, err_bad = resolve_usage_update_policy({}, explicit_mode="unknown_mode")
        self.assertIsNone(policy_bad)
        self.assertIsNotNone(err_bad)
        with tempfile.TemporaryDirectory() as tmp_dir:
            blocked_bad = run_step(
                ledger_path=Path(tmp_dir) / "bad_usage.json",
                skill_names=(),
                usage_update_mode="unknown_mode",
            )
            self.assertEqual(blocked_bad["status"], "blocked")
            self.assertIn("usage_update_mode", blocked_bad["reason"])

        # 3. urllib_http_transport preserves Retry-After header from HTTPError 429 responses.
        http_err = urllib_error.HTTPError(
            url="http://localhost:8000/v1/chat/completions",
            code=429,
            msg="Too Many Requests",
            hdrs={"Retry-After": "45"},  # type: ignore[arg-type]
            fp=io.BytesIO(b"rate limit exceeded"),
        )
        with patch("adapters.transport.urllib_request.urlopen", side_effect=http_err):
            resp = urllib_http_transport(
                "http://localhost:8000/v1/chat/completions",
                {},
                b"{}",
                5,
            )
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(resp.headers.get("Retry-After"), "45")
        classified = classify_http_status_error(
            resp.status_code,
            model_id="local_vllm_high_throughput",
            safe_detail=resp.body,
            retry_after_seconds=45,
        )
        self.assertEqual(classified.retry_after_seconds, 45)

        # 4. Unexpected RuntimeError still propagates cleanly leaving disk Ledger intact.
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger_path = Path(tmp_dir) / "crash_safe.json"
            first = run_step(ledger_path=ledger_path, skill_names=())
            self.assertEqual(first["status"], "committed")
            snapshot_before = ledger_path.read_text(encoding="utf-8")

            def crashing_handler(_slice: dict[str, Any]) -> dict[str, Any]:
                raise RuntimeError("simulated handler crash")

            with self.assertRaisesRegex(RuntimeError, "simulated handler crash"):
                run_step(
                    ledger_path=ledger_path,
                    skill_names=(),
                    handler=crashing_handler,
                    pacing_mode="sleep_enabled",
                    usage_update_mode="propagate_to_caller",
                )
            self.assertEqual(ledger_path.read_text(encoding="utf-8"), snapshot_before)


if __name__ == "__main__":
    unittest.main()
