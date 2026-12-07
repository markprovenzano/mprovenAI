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

from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    model_activation_check,
    module_boundary_check,
    scan_text_for_secrets,
    static_security_scan,
)
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.harness import load_state, run_step
from mprovenAI.harness.reflect_readme import (
    STATUS_END_MARKER,
    STATUS_START_MARKER,
    apply_reflection,
)
from mprovenAI.harness.routing import route_from_catalogs
from mprovenAI.harness.run_gates import check_catalog_integrity, check_skill_contracts
from mprovenAI.harness.runtime_policy import (
    RL_TRAJECTORY_SCHEMA_PATH,
    ROADBLOCK_SCHEMA_PATH,
    build_plain_english_guidance,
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
        models_data = json.loads(Path("catalogs/models.json").read_text(encoding="utf-8"))
        by_id = {entry["model_id"]: entry for entry in models_data["models"]}
        self.assertIn("local_gpu_default", by_id)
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
        local_slot = by_id["local_gpu_default"]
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

        # catalogs/gates.json omits retired skills/*.md scopes.
        gates_text = Path("catalogs/gates.json").read_text(encoding="utf-8")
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
        with tempfile.TemporaryDirectory() as tmp_dir:
            copy_readme = Path(tmp_dir) / "README.md"
            copy_readme.write_text(
                readme_text.replace("36 active", "0 active"),
                encoding="utf-8",
            )
            self.assertTrue(
                apply_reflection("catalogs/gates.json", str(copy_readme), "reflect_status")
            )
            refreshed = copy_readme.read_text(encoding="utf-8")
            self.assertIn("## Architectural Direction", refreshed)
            self.assertIn("36 active", refreshed)
            self.assertNotIn("0 active", refreshed)

        agents_text = Path("AGENTS.md").read_text(encoding="utf-8")
        self.assertEqual(negative_framing_detector(agents_text), [])
        self.assertEqual(stateful_drift_detector(agents_text), [])
        self.assertIn("catalogs/skills.json", agents_text)
        self.assertIn("catalogs/roadmap.json", agents_text)
        self.assertIn("adapters/", agents_text)
        self.assertIn("RL", agents_text)
        self.assertNotIn("skills/init-microstep.md", agents_text)

    def test_roadmap_catalog_gates_and_boundary_checks_pass_for_slice_5_6(self) -> None:
        """Roadmap records 5.5 completed (#61), 5.6 in_progress, and planned 5.7/5.8 slices."""
        roadmap = json.loads(Path("catalogs/roadmap.json").read_text(encoding="utf-8"))
        schema = load_schema(Path("catalogs/schemas/roadmap.json"))
        self.assertEqual(validate_payload(roadmap, schema), [])

        by_id = {entry["slice_id"]: entry for entry in roadmap["slices"]}
        self.assertEqual(by_id["5.5"]["status"], "completed")
        self.assertEqual(by_id["5.5"]["pr_ref"], "#61")
        self.assertEqual(by_id["5.6"]["status"], "in_progress")
        self.assertEqual(by_id["5.7"]["status"], "planned")
        self.assertIn("Onboarding", by_id["5.7"]["title"])
        self.assertIn("Labeling", by_id["5.7"]["title"])
        self.assertEqual(by_id["5.8"]["status"], "planned")
        self.assertIn("Claim-vs.-Execution", by_id["5.8"]["title"])
        self.assertIn("Hallucination", by_id["5.8"]["title"])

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
        models_data = json.loads(Path("catalogs/models.json").read_text(encoding="utf-8"))
        secrets_data = json.loads(Path("catalogs/secrets.json").read_text(encoding="utf-8"))
        models = models_data["models"]
        by_id = {entry["model_id"]: entry for entry in models}

        expanded = expand_catalog_fallback_chain(["local_vllm_high_throughput"], by_id)
        self.assertEqual(
            expanded,
            [
                "local_vllm_high_throughput",
                "local_gpu_default",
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
            ["local_vllm_high_throughput", "local_gpu_default", "coordination_routed_default"],
        )
        self.assertEqual(attempts[0]["failure_id"], "model_unavailable")
        self.assertEqual(attempts[1]["failure_id"], "rate_limit_exceeded")
        self.assertEqual(attempts[2]["status"], "succeeded")
        self.assertEqual(responses[0].model_id, "coordination_routed_default")

    def test_all_offline_and_quota_exhausted_paths_emit_roadblocks_trajectories_and_guidance(
        self,
    ) -> None:
        """Exhausted fallback chains retry via resilience.json and emit plain-English guidance."""
        models = json.loads(Path("catalogs/models.json").read_text(encoding="utf-8"))["models"]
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
            ["local_gpu_default"],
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
            self.assertIn("model_unavailable", res["failure_ids"])
            self.assertIn("local_gpu_default", res["attempted_models"])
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
            ["local_gpu_default"],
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
        self.assertEqual(url_err.exception.failure_id, "model_unavailable")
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
        self.assertIn("local_gpu_default", healthy["fallback_chain_candidates"])
        self.assertIn("local_vllm_high_throughput", healthy["fallback_chain_candidates"])

        # Quota-exhausted usage snapshot blocks cleanly when require_model_slot=True.
        exhausted_usage = {
            "snapshot_at_utc": "2026-12-06T12:00:00Z",
            "scope": "workspace",
            "remaining_budget_usd": 0.0,
            "period_budget_usd": 50.0,
            "quota_headroom_ratio": 0.0,
            "models": [
                {"model_id": slot, "health_status": "rate_limited", "remaining_rpm": 0}
                for slot in (
                    "local_gpu_default",
                    "local_cpu_fast",
                    "local_vllm_high_throughput",
                    "coordination_routed_default",
                    "cloud_reasoning_high_stakes",
                    "cloud_long_context_synthesis",
                )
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
                {"model_id": slot, "health_status": "unavailable"}
                for slot in (
                    "local_gpu_default",
                    "local_cpu_fast",
                    "local_vllm_high_throughput",
                    "coordination_routed_default",
                    "cloud_reasoning_high_stakes",
                    "cloud_long_context_synthesis",
                )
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


if __name__ == "__main__":
    unittest.main()
