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
    GenericCatalogModelAdapter,
    HttpTransportResponse,
    ModelAdapter,
    ModelInvocationResponse,
    SecretValue,
    build_model_request_from_catalog,
    build_step_handler_from_adapter,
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
from mprovenAI.harness.run_gates import check_catalog_integrity, check_skill_contracts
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
            any("output schema missing" in err for err in validate_inline_skill_entry(missing_schema_entry))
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


if __name__ == "__main__":
    unittest.main()
