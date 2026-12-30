"""Unit and opt-in live tests for model onboarding, routed execution, and multi-tier delegation."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib import error as urllib_error

from adapters import (
    DEFAULT_HEALTH_PATHS,
    REDACTED_SECRET_PLACEHOLDER,
    AdapterTransportError,
    EnvSecretResolver,
    GenericCatalogModelAdapter,
    HttpTransportResponse,
    SecretResolverRegistry,
    SecretValue,
    build_default_secret_resolver_registry,
    build_live_execution_handler,
    build_model_request_from_catalog,
    build_routed_step_handler,
    resolve_probe_paths,
    urllib_http_get_probe,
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
from mprovenAI.harness.harness import load_state, run_loop, run_step
from mprovenAI.harness.routing import load_models_catalog, load_routers_catalog, route_from_catalogs
from mprovenAI.harness.runtime_policy import RL_TRAJECTORY_SCHEMA_PATH, ROADBLOCK_SCHEMA_PATH
from mprovenAI.harness.validate import (
    STEP_DECISION_SCHEMA_PATH,
    build_step_decision,
    load_schema,
    validate_payload,
)


class _StubSecretResolver:
    """In-memory external secret-store resolver for deterministic multi-backend tests."""

    def __init__(self, adapter_id: str, secrets: Mapping[str, str]) -> None:
        self._adapter_id = adapter_id
        self._secrets = dict(secrets)
        self.resolved_refs: list[str] = []

    @property
    def adapter_id(self) -> str:
        return self._adapter_id

    def supports_environment(self, environment: str) -> bool:
        return environment in {"local", "cloud_computer", "github"}

    def resolve(self, secret_ref: str, *, environment: str = "local") -> SecretValue:
        if not self.supports_environment(environment):
            raise PermissionError(f"environment {environment!r} excluded")
        if secret_ref not in self._secrets:
            raise KeyError(f"secret missing: {secret_ref}")
        self.resolved_refs.append(secret_ref)
        return SecretValue(self._secrets[secret_ref], ref=secret_ref)


class _FakeProbeResponse:
    """Minimal context-manager stand-in for stdlib ``urllib.request.urlopen`` GET probes."""

    def __init__(self, payload: str, status: int = 200) -> None:
        self._payload = payload.encode("utf-8")
        self.status = status
        self.headers = {"Content-Type": "application/json"}

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> _FakeProbeResponse:
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        return None


class TestLocalAndCloudOnboardingReadiness(unittest.TestCase):
    """Verify local/cloud onboarding readiness, overrides, endpoint probes, and redaction."""

    def test_bundle_and_guided_onboarding_support_cloud_endpoint_overrides_and_probes(self) -> None:
        """Cloud slots with null endpoints validate cleanly with user overrides and probes."""
        models_catalog, _err = load_catalog_payload(Path("catalogs/models.json"))
        assert models_catalog is not None
        secrets_catalog = json.loads(Path("catalogs/secrets.json").read_text(encoding="utf-8"))
        by_id = {entry["model_id"]: entry for entry in models_catalog["models"]}

        synthetic_cloud_key = "".join(["sk-proj-", "Q" * 24])
        synthetic_fast_key = "".join(["sk-proj-", "F" * 24])
        fake_env = {"MPROVENAI_SECRET_WORKSPACE_CLOUD_FAST_API_KEY": synthetic_fast_key}
        openbao_stub = _StubSecretResolver(
            "openbao",
            {"secret://openbao/workspace/litellm_api_key": synthetic_cloud_key},
        )
        registry = SecretResolverRegistry(
            [EnvSecretResolver(env_getter=fake_env.get), openbao_stub],
            secrets_catalog=secrets_catalog,
        )

        probe_calls: list[dict[str, Any]] = []

        def fake_probe(
            url: str, headers: Mapping[str, str], _timeout: int
        ) -> HttpTransportResponse:
            probe_calls.append({"url": url, "headers": dict(headers)})
            if "localhost:11434" in url:
                return HttpTransportResponse(
                    status_code=200,
                    body=json.dumps({"data": [{"id": "synth-local:7b-instruct"}]}),
                    headers={},
                    latency_ms=8,
                )
            if "offline-host" in url:
                raise AdapterTransportError(
                    f"connection refused with Bearer {synthetic_cloud_key}",
                    failure_id="model_unavailable",
                )
            return HttpTransportResponse(
                status_code=200,
                body=json.dumps({"data": [{"id": "reasoning-tier-v1"}]}),
                headers={},
                latency_ms=35,
            )

        # 1. Local Ollama slot passes readiness and opt-in reachability probe.
        local_report = verify_guided_model_onboarding(
            by_id["local_ollama_qwen3_8_27b"],
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            probe_endpoint=True,
            probe_transport=fake_probe,
        )
        self.assertTrue(local_report["ready"], local_report["issues"])
        assert local_report["endpoint_probe"] is not None
        self.assertTrue(local_report["endpoint_probe"]["reachable"])
        self.assertEqual(
            local_report["endpoint_probe"]["discovered_models"],
            ["synth-local:7b-instruct"],
        )

        # 2. Cloud reasoning slot with null catalog endpoint passes via user endpoint_url_override.
        cloud_report = verify_guided_model_onboarding(
            by_id["cloud_reasoning_high_stakes"],
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            secret_resolver=registry,
            probe_secret=True,
            endpoint_url_override="https://proxy.example.internal/v1",
            upstream_model_override="reasoning-tier-v1",
            probe_endpoint=True,
            probe_transport=fake_probe,
        )
        self.assertTrue(cloud_report["ready"], cloud_report["issues"])
        self.assertTrue(cloud_report["secret_resolved"])
        self.assertNotIn(synthetic_cloud_key, repr(cloud_report))
        self.assertEqual(
            probe_calls[-1]["headers"]["Authorization"],
            f"Bearer {synthetic_cloud_key}",
        )

        # 3. Offline endpoint probe surfaces clean redacted diagnostics without leaking secrets.
        offline_report = verify_guided_model_onboarding(
            by_id["cloud_reasoning_high_stakes"],
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            secret_resolver=registry,
            endpoint_url_override="https://offline-host.example/v1",
            probe_endpoint=True,
            probe_transport=fake_probe,
        )
        self.assertFalse(offline_report["ready"])
        self.assertNotIn(synthetic_cloud_key, repr(offline_report))
        self.assertIn(REDACTED_SECRET_PLACEHOLDER, repr(offline_report))

        # 4. Bundle onboarding validates local + cloud slots together using endpoint overrides.
        adapter = GenericCatalogModelAdapter.for_catalog_models(models_catalog)
        bundle = validate_model_onboarding_bundle(
            [
                by_id["local_ollama_qwen3_8b"],
                by_id["local_openai_compatible_workstation"],
                by_id["cloud_fast_routine_routed"],
                by_id["cloud_reasoning_high_stakes"],
            ],
            adapters=adapter,
            secret_resolver=registry,
            secrets_catalog=secrets_catalog,
            probe_secrets=True,
            endpoint_url_overrides={
                "cloud_fast_routine_routed": "https://fast.example.internal/v1",
                "cloud_reasoning_high_stakes": "https://proxy.example.internal/v1",
            },
        )
        self.assertEqual(bundle["status"], "ready", bundle)
        self.assertEqual(len(bundle["ready_slots"]), 4)
        self.assertNotIn(synthetic_cloud_key, repr(bundle))
        self.assertNotIn(synthetic_fast_key, repr(bundle))

    def test_urllib_http_get_probe_handles_ok_http_error_and_invalid_urls(self) -> None:
        """Stdlib GET probe rejects non-HTTP schemes and normalizes OK and HTTPError responses."""
        with self.assertRaises(ValueError):
            urllib_http_get_probe("file:///etc/hosts", {}, 2)

        with patch(
            "adapters.transport.urllib_request.urlopen",
            return_value=_FakeProbeResponse('{"models": [{"name": "local-fast:latest"}]}', 200),
        ):
            ok_resp = urllib_http_get_probe("http://localhost:11434/api/tags", {}, 3)
            self.assertEqual(ok_resp.status_code, 200)

        http_err = urllib_error.HTTPError(
            url="https://api.example.internal/v1/models",
            code=401,
            msg="Unauthorized",
            hdrs={},  # type: ignore[arg-type]
            fp=io.BytesIO(b"unauthorized"),
        )
        with patch("adapters.transport.urllib_request.urlopen", side_effect=http_err):
            err_resp = urllib_http_get_probe("https://api.example.internal/v1/models", {}, 3)
            self.assertEqual(err_resp.status_code, 401)

    def test_ollama_base_url_and_404_subpath_fallback_preserve_real_error_reporting(self) -> None:  # noqa: PLR0915
        """Ollama bare/v1 URLs and 404/405 subpath fallbacks succeed while real failures surface."""
        models_catalog, _err = load_catalog_payload(Path("catalogs/models.json"))
        assert models_catalog is not None
        secrets_catalog = json.loads(Path("catalogs/secrets.json").read_text(encoding="utf-8"))
        by_id = {entry["model_id"]: entry for entry in models_catalog["models"]}
        ollama_slot = by_id["local_ollama_qwen3_8_27b"]

        # 1. Bare http://localhost:11434 hits /v1/models and builds /v1/chat/completions cleanly.
        seen_urls: list[str] = []

        def ollama_v1_models_probe(
            url: str, _headers: Mapping[str, str], _timeout: int
        ) -> HttpTransportResponse:
            seen_urls.append(url)
            if url == "http://localhost:11434/v1/models":
                return HttpTransportResponse(
                    status_code=200,
                    body=json.dumps({"data": [{"id": "synth-local:32b"}]}),
                    headers={},
                    latency_ms=6,
                )
            return HttpTransportResponse(status_code=404, body="404 page not found", headers={})

        bare_report = verify_guided_model_onboarding(
            ollama_slot,
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            endpoint_url_override="http://localhost:11434",
            upstream_model_override="synth-local:32b",
            probe_endpoint=True,
            probe_transport=ollama_v1_models_probe,
        )
        self.assertTrue(bare_report["ready"], bare_report["guidance"])
        assert bare_report["endpoint_probe"] is not None
        self.assertEqual(bare_report["endpoint_probe"]["url"], "http://localhost:11434/v1/models")
        self.assertEqual(bare_report["endpoint_probe"]["discovered_models"], ["synth-local:32b"])
        self.assertFalse(bare_report["endpoint_probe"]["fallback_used"])
        self.assertEqual(seen_urls, ["http://localhost:11434/v1/models"])

        # Bare http://localhost:11434 and .../v1 both resolve /v1/chat/completions cleanly.
        adapter = GenericCatalogModelAdapter.for_catalog_models(models_catalog)
        for endpoint_variant in ("http://localhost:11434", "http://localhost:11434/v1"):
            req = build_model_request_from_catalog(
                ollama_slot,
                {"phase": "INIT"},
                endpoint_url_override=endpoint_variant,
                upstream_model_override="synth-local:32b",
            )
            self.assertEqual(
                adapter.build_request_url(req),
                "http://localhost:11434/v1/chat/completions",
            )

        # 2. 404 on /v1/models falls back cleanly to /api/tags and discovers models.
        tags_calls: list[str] = []

        def ollama_tags_only_probe(
            url: str, _headers: Mapping[str, str], _timeout: int
        ) -> HttpTransportResponse:
            tags_calls.append(url)
            if url == "http://localhost:11434/api/tags":
                return HttpTransportResponse(
                    status_code=200,
                    body=json.dumps({"models": [{"name": "synth-local:32b"}]}),
                    headers={},
                    latency_ms=9,
                )
            return HttpTransportResponse(status_code=404, body="404 page not found", headers={})

        tags_report = verify_guided_model_onboarding(
            ollama_slot,
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            endpoint_url_override="http://localhost:11434",
            probe_endpoint=True,
            probe_transport=ollama_tags_only_probe,
        )
        self.assertTrue(tags_report["ready"], tags_report["guidance"])
        assert tags_report["endpoint_probe"] is not None
        self.assertEqual(tags_report["endpoint_probe"]["url"], "http://localhost:11434/api/tags")
        self.assertEqual(tags_report["endpoint_probe"]["discovered_models"], ["synth-local:32b"])
        self.assertTrue(tags_report["endpoint_probe"]["fallback_used"])
        self.assertEqual(
            tags_calls,
            ["http://localhost:11434/v1/models", "http://localhost:11434/api/tags"],
        )

        # 3. 404 on /v1/models and /api/tags falls back to root liveness '/' ("Ollama is running").
        root_report = verify_guided_model_onboarding(
            ollama_slot,
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            endpoint_url_override="http://localhost:11434/v1",
            probe_endpoint=True,
            probe_transport=lambda url, _h, _t: (
                HttpTransportResponse(status_code=200, body="Ollama is running", headers={})
                if url == "http://localhost:11434/"
                else HttpTransportResponse(status_code=404, body="404 page not found", headers={})
            ),
        )
        self.assertTrue(root_report["ready"], root_report["guidance"])
        assert root_report["endpoint_probe"] is not None
        self.assertEqual(root_report["endpoint_probe"]["url"], "http://localhost:11434/")
        self.assertTrue(root_report["endpoint_probe"]["fallback_used"])
        self.assertEqual(root_report["endpoint_probe"]["discovered_models"], [])

        # 4. OpenAI-compatible 404/405 falls back to catalog /health; adapter defaults work too.
        oai_calls: list[str] = []

        def health_only_probe(
            url: str, _headers: Mapping[str, str], _timeout: int
        ) -> HttpTransportResponse:
            oai_calls.append(url)
            if url.endswith("/health"):
                return HttpTransportResponse(status_code=200, body='{"status":"ok"}', headers={})
            status = 405 if url.endswith("/models") else 404
            return HttpTransportResponse(status_code=status, body="not allowed", headers={})

        vllm_report = verify_guided_model_onboarding(
            by_id["local_vllm_high_throughput"],
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            endpoint_url_override="http://localhost:8000",
            probe_endpoint=True,
            probe_transport=health_only_probe,
        )
        self.assertTrue(vllm_report["ready"], vllm_report["guidance"])
        self.assertEqual(
            oai_calls,
            [
                "http://localhost:8000/models",
                "http://localhost:8000/v1/models",
                "http://localhost:8000/health",
            ],
        )

        # Adapter-configurable default_health_paths applies when slot omits health_paths.
        custom_adapter = GenericCatalogModelAdapter.for_openai_compatible_family(
            default_health_paths=("/readyz",),
            http_probe=lambda url, _h, _t: (
                HttpTransportResponse(status_code=200, body="ok", headers={})
                if url == "http://localhost:9000/readyz"
                else HttpTransportResponse(status_code=404, body="missing", headers={})
            ),
        )
        self.assertEqual(
            resolve_probe_paths({"model_id": "bare"}, default_health_paths=DEFAULT_HEALTH_PATHS),
            DEFAULT_HEALTH_PATHS,
        )
        custom_probe = custom_adapter.probe_endpoint_reachability(
            {
                "model_id": "custom_local",
                "adapter_type": "openai_compatible",
                "endpoint_url": "http://localhost:9000",
            }
        )
        self.assertTrue(custom_probe["reachable"])
        self.assertEqual(custom_probe["url"], "http://localhost:9000/readyz")

        # 5. Persistent 404 across all fallback paths reports actionable error and attempted URLs.
        all_404 = verify_guided_model_onboarding(
            ollama_slot,
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            endpoint_url_override="http://localhost:11434",
            probe_endpoint=True,
            probe_transport=lambda _u, _h, _t: HttpTransportResponse(
                status_code=404, body="404 page not found", headers={}
            ),
        )
        self.assertFalse(all_404["ready"])
        assert all_404["endpoint_probe"] is not None
        self.assertEqual(all_404["endpoint_probe"]["status_code"], 404)
        self.assertEqual(
            all_404["endpoint_probe"]["attempted_urls"],
            [
                "http://localhost:11434/v1/models",
                "http://localhost:11434/api/tags",
                "http://localhost:11434/models",
                "http://localhost:11434/",
            ],
        )
        self.assertIn("health_paths", all_404["guidance"])

        # 6. Auth (401), server error (503), and offline errors halt on first attempt cleanly.
        auth_calls: list[str] = []

        def auth_fail_probe(url: str, _h: Mapping[str, str], _t: int) -> HttpTransportResponse:
            auth_calls.append(url)
            return HttpTransportResponse(status_code=401, body="unauthorized", headers={})

        auth_probe = adapter.probe_endpoint_reachability(
            ollama_slot,
            endpoint_url_override="http://localhost:11434",
            probe_transport=auth_fail_probe,
        )
        self.assertFalse(auth_probe["reachable"])
        self.assertEqual(auth_probe["status_code"], 401)
        self.assertEqual(len(auth_calls), 1)
        self.assertIn("secret://", auth_probe["guidance"])

        offline_calls: list[str] = []

        def refuse_probe(url: str, _h: Mapping[str, str], _t: int) -> HttpTransportResponse:
            offline_calls.append(url)
            raise AdapterTransportError(f"connection refused at {url}")

        offline_probe = adapter.probe_endpoint_reachability(
            ollama_slot,
            endpoint_url_override="http://localhost:11434",
            probe_transport=refuse_probe,
        )
        self.assertFalse(offline_probe["reachable"])
        self.assertIsNone(offline_probe["status_code"])
        self.assertEqual(len(offline_calls), 1)


class TestMultiTierDelegationRoutingAndExecution(unittest.TestCase):
    """Verify catalog-driven multi-tier delegation routing, fallback, and live-style execution."""

    def test_multi_tier_delegation_routes_routine_local_vs_complex_cloud_declaratively(
        self,
    ) -> None:
        """Catalog rules separate routine local microsteps from complex high-stakes reasoning."""
        # 1. Routine minimal goal selects first active/planned routine_local slot.
        routine_dec, routine_err = route_from_catalogs(
            goal={
                "complexity": "minimal",
                "task_priority": "low",
                "delegation_tier": "routine_local",
            },
            allowed_model_statuses=("active", "planned"),
        )
        self.assertIsNone(routine_err)
        assert routine_dec is not None
        self.assertEqual(routine_dec["selected_model_id"], "local_openai_compatible_workstation")
        self.assertEqual(routine_dec["selected_delegation_tier"], "routine_local")
        self.assertEqual(routine_dec["matched_rule_id"], "delegation_routine_local")

        # 2. High-stakes goal routes to complex_reasoning cloud slot even for short prompts.
        complex_dec, complex_err = route_from_catalogs(
            goal={
                "complexity": "high_stakes",
                "task_priority": "critical",
                "required_capabilities": ["extended_reasoning"],
            },
            estimated_input_tokens=1500,
            allowed_model_statuses=("active", "planned"),
        )
        self.assertIsNone(complex_err)
        assert complex_dec is not None
        self.assertEqual(complex_dec["selected_model_id"], "cloud_reasoning_high_stakes")
        self.assertEqual(complex_dec["selected_delegation_tier"], "complex_reasoning")
        self.assertEqual(complex_dec["matched_rule_id"], "high_stakes_reasoning")

        # 3. Newly onboarded slot matching delegation_tier is discovered without router edits.
        models, _ = load_models_catalog()
        routers, _ = load_routers_catalog()
        router = next(r for r in routers if r["router_id"] == "deterministic_rule_router")
        custom_local = {
            **next(m for m in models if m["model_id"] == "local_ollama_qwen3_8b"),
            "model_id": "local_newly_onboarded_routine",
            "delegation_tier": "routine_local",
            "status": "active",
        }
        all_offline_defaults = {
            "snapshot_at_utc": "2026-12-07T10:00:00Z",
            "scope": "workspace",
            "remaining_budget_usd": 20.0,
            "period_budget_usd": 50.0,
            "models": [
                {"model_id": "local_ollama_qwen3_8b", "health_status": "unavailable"},
                {"model_id": "local_openai_compatible_workstation", "health_status": "unavailable"},
                {"model_id": "local_ollama_qwen3_8_27b", "health_status": "unavailable"},
                {"model_id": "cloud_fast_routine_routed", "health_status": "unavailable"},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp_dir:
            custom_models_path = Path(tmp_dir) / "models.json"
            custom_models_path.write_text(
                json.dumps({"models": [*models, custom_local]}),
                encoding="utf-8",
            )
            discovered_dec, disc_err = route_from_catalogs(
                models_catalog_path=custom_models_path,
                goal={"complexity": "minimal", "delegation_tier": "routine_local"},
                usage_snapshot=all_offline_defaults,
                allowed_model_statuses=("active", "planned"),
            )
            self.assertIsNone(disc_err)
            assert discovered_dec is not None
            self.assertEqual(discovered_dec["selected_model_id"], "local_newly_onboarded_routine")

            # 4. Strict delegation tier policy excludes non-matching tiers cleanly.
            strict_router_path = Path(tmp_dir) / "routers.json"
            strict_router = {
                **router,
                "delegation_policy": {
                    **router["delegation_policy"],
                    "enforce_strict_tier": True,
                },
            }
            strict_router_path.write_text(
                json.dumps({"routers": [strict_router]}), encoding="utf-8"
            )
            strict_dec, strict_err = route_from_catalogs(
                routers_catalog_path=strict_router_path,
                goal={"complexity": "standard", "delegation_tier": "extended_synthesis"},
                allowed_model_statuses=("active", "planned"),
            )
            self.assertIsNone(strict_err)
            assert strict_dec is not None
            self.assertEqual(strict_dec["selected_model_id"], "cloud_long_context_synthesis")
            self.assertIn("local_ollama_qwen3_8_27b", strict_dec["rejected_candidates"])

    def test_routed_handler_executes_multi_tier_local_and_cloud_steps_with_failover_and_redaction(  # noqa: PLR0915
        self,
    ) -> None:
        """One routed handler executes local and cloud steps plus offline failover."""
        models_catalog, _err = load_catalog_payload(Path("catalogs/models.json"))
        assert models_catalog is not None
        secrets_catalog = json.loads(Path("catalogs/secrets.json").read_text(encoding="utf-8"))
        step_schema = load_schema(STEP_DECISION_SCHEMA_PATH)
        traj_schema = load_schema(RL_TRAJECTORY_SCHEMA_PATH)
        rb_schema = load_schema(ROADBLOCK_SCHEMA_PATH)

        synthetic_cloud_key = "".join(["sk-proj-", "Z" * 24])
        synthetic_fast_key = "".join(["sk-proj-", "Y" * 24])
        fake_env = {"MPROVENAI_SECRET_WORKSPACE_CLOUD_FAST_API_KEY": synthetic_fast_key}
        openbao_stub = _StubSecretResolver(
            "openbao",
            {"secret://openbao/workspace/litellm_api_key": synthetic_cloud_key},
        )
        registry = SecretResolverRegistry(
            [EnvSecretResolver(env_getter=fake_env.get), openbao_stub],
            secrets_catalog=secrets_catalog,
        )

        transport_log: list[dict[str, Any]] = []
        offline_urls: set[str] = set()

        def multi_tier_transport(
            url: str,
            headers: Mapping[str, str],
            body: bytes,
            _timeout: int,
        ) -> HttpTransportResponse:
            decoded = json.loads(body.decode("utf-8"))
            transport_log.append({"url": url, "headers": dict(headers), "model": decoded["model"]})
            if any(marker in url for marker in offline_urls):
                raise ConnectionError(f"local endpoint offline at {url}")
            delta = build_step_decision(
                phase_delta="COMPLETE",
                handoff_summary=f"Outcome: executed step cleanly on {decoded['model']}.",
                decision_status="proceed",
            )
            return HttpTransportResponse(
                status_code=200,
                body=json.dumps(
                    {
                        "choices": [{"message": {"content": json.dumps(delta)}}],
                        "usage": {"prompt_tokens": 180, "completion_tokens": 60},
                    }
                ),
                headers={"Content-Type": "application/json"},
                latency_ms=25,
            )

        unpaused_models = {
            "models": [
                {**m, "status": "planned"} if m.get("status") == "paused" else m
                for m in models_catalog["models"]
            ]
        }
        handler = build_live_execution_handler(
            unpaused_models,
            secrets_catalog=secrets_catalog,
            secret_resolver=registry,
            output_schema=step_schema,
            endpoint_url_overrides={
                "coordination_routed_default": "https://coord.example.internal/v1",
                "cloud_reasoning_high_stakes": "https://reasoning.example.internal/v1",
                "cloud_fast_routine_routed": "https://fast-cloud.example.internal/v1",
            },
            upstream_model_overrides={
                "local_ollama_qwen3_8b": "synth-local:3b-instruct",
                "local_ollama_qwen3_8_27b": "synth-local:14b-instruct",
                "cloud_reasoning_high_stakes": "reasoning-tier-v1",
                "cloud_fast_routine_routed": "fast-cloud-v1",
            },
            http_transport=multi_tier_transport,
            usage_update_policy={"mode": "propagate_to_caller"},
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            unpaused_models_path = root / "models.json"
            unpaused_models_path.write_text(json.dumps(unpaused_models), encoding="utf-8")

            # 1. Routine microstep routes to local_ollama_qwen3_8b (zero external credentials).
            routine_ledger = root / "routine.json"
            routine_res = run_step(
                ledger_path=routine_ledger,
                skill_names=(),
                handler=handler,
                models_catalog_path=unpaused_models_path,
                goal={
                    "complexity": "minimal",
                    "task_priority": "low",
                    "delegation_tier": "routine_local",
                },
                allow_planned_models=True,
                require_model_slot=True,
            )
            self.assertEqual(routine_res["status"], "committed", routine_res)
            self.assertEqual(transport_log[-1]["url"], "http://localhost:11434/v1/chat/completions")
            self.assertEqual(transport_log[-1]["model"], "synth-local:3b-instruct")
            self.assertNotIn("Authorization", transport_log[-1]["headers"])
            self.assertEqual(
                routine_res["telemetry_events"][0]["selected_model_id"], "local_ollama_qwen3_8b"
            )
            self.assertEqual(
                routine_res["telemetry_events"][0]["selected_delegation_tier"],
                "routine_local",
            )
            self.assertEqual(validate_payload(routine_res["telemetry_events"][0], traj_schema), [])

            # 2. Complex high-stakes step routes to cloud_reasoning_high_stakes with secret:// auth.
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
            self.assertEqual(
                transport_log[-1]["url"],
                "https://reasoning.example.internal/v1/chat/completions",
            )
            self.assertEqual(
                transport_log[-1]["headers"]["Authorization"],
                f"Bearer {synthetic_cloud_key}",
            )
            self.assertEqual(
                complex_res["telemetry_events"][0]["selected_delegation_tier"],
                "complex_reasoning",
            )
            self.assertNotIn(synthetic_cloud_key, complex_ledger.read_text(encoding="utf-8"))
            self.assertNotIn(synthetic_cloud_key, repr(complex_res))
            self.assertEqual(scan_text_for_secrets(json.dumps(complex_res)), [])

            # 3. Offline local Ollama + workstation fails over cleanly to cloud_fast_routine_routed.
            offline_urls.update({"localhost:11434", "localhost:1234", "localhost:8000"})
            usage_updates: list[dict[str, Any]] = []
            failover_ledger = root / "failover.json"
            failover_res = run_step(
                ledger_path=failover_ledger,
                skill_names=(),
                handler=handler,
                models_catalog_path=unpaused_models_path,
                goal={
                    "complexity": "minimal",
                    "task_priority": "normal",
                    "delegation_tier": "routine_local",
                    "usage_update_mode": "propagate_to_caller",
                },
                allow_planned_models=True,
                require_model_slot=True,
                usage_snapshot_callback=lambda snap: usage_updates.append(dict(snap)),
            )
            self.assertEqual(failover_res["status"], "committed", failover_res)
            self.assertEqual(
                failover_res["telemetry_events"][0]["selected_model_id"],
                "cloud_fast_routine_routed",
            )
            self.assertIn("local_ollama_qwen3_8b", failover_res["attempted_models"])
            self.assertIn("cloud_fast_routine_routed", failover_res["attempted_models"])
            self.assertTrue(usage_updates)
            updated_by_id = {m["model_id"]: m for m in usage_updates[-1]["models"]}
            self.assertEqual(updated_by_id["local_ollama_qwen3_8b"]["health_status"], "unavailable")
            self.assertEqual(updated_by_id["cloud_fast_routine_routed"]["health_status"], "healthy")
            self.assertNotIn(synthetic_fast_key, repr(failover_res))
            self.assertEqual(validate_payload(failover_res["telemetry_events"][0], traj_schema), [])

            # 4. All slots offline blocks cleanly with redacted roadblock and intact disk Ledger.
            offline_urls.update({"example.internal"})
            blocked_ledger = root / "blocked.json"
            blocked_res = run_loop(
                ledger_path=blocked_ledger,
                skill_names=(),
                handler=handler,
                goal={"complexity": "minimal", "delegation_tier": "routine_local"},
                allow_planned_models=True,
                require_model_slot=True,
            )
            self.assertEqual(blocked_res["status"], "blocked")
            self.assertFalse(blocked_ledger.exists())
            last_res = blocked_res["last_result"]
            self.assertIn("endpoint_unreachable", last_res["failure_ids"])
            self.assertTrue(last_res["user_guidance"])
            self.assertEqual(validate_payload(last_res["roadblock_record"], rb_schema), [])
            self.assertEqual(validate_payload(last_res["telemetry_events"][0], traj_schema), [])
            self.assertEqual(scan_text_for_secrets(json.dumps(blocked_res)), [])

    def test_routed_handler_respects_default_candidates_and_layer_purity_invariants(self) -> None:
        """Unbound build_routed_step_handler uses default candidates while purity gates pass."""
        models_catalog, _err = load_catalog_payload(Path("catalogs/models.json"))
        assert models_catalog is not None
        adapter = GenericCatalogModelAdapter.for_catalog_models(
            models_catalog,
            http_transport=lambda _u, _h, _b, _t: HttpTransportResponse(
                status_code=200,
                body=json.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": json.dumps(
                                        build_step_decision(
                                            phase_delta="INIT_COMPLETE",
                                            handoff_summary="Outcome: unbound candidate ok.",
                                        )
                                    )
                                }
                            }
                        ],
                        "usage": {"prompt_tokens": 50, "completion_tokens": 20},
                    }
                ),
                headers={},
                latency_ms=10,
            ),
        )
        handler = build_routed_step_handler(
            models_catalog,
            adapter,
            default_candidate_model_ids=["local_ollama_qwen3_8_27b"],
        )
        delta = handler({"phase": "INIT"})
        self.assertEqual(delta["phase_delta"], "INIT_COMPLETE")
        scoped_py = [
            Path("adapters/transport.py"),
            Path("adapters/contracts.py"),
            *sorted(Path("adapters/transport_parts").glob("*.py")),
            *sorted(Path("adapters/contract_parts").glob("*.py")),
        ]
        self.assertEqual(module_boundary_check(), [])
        self.assertEqual(complexity_cap_check(scoped_py, max_complexity=10), [])
        self.assertEqual(static_security_scan(scoped_py), [])

    @unittest.skipUnless(
        os.environ.get("MPROVENAI_RUN_LIVE_SMOKE") == "1",
        "Opt-in live endpoint smoke test; set MPROVENAI_RUN_LIVE_SMOKE=1 to exercise live models.",
    )
    def test_opt_in_live_local_endpoint_smoke_execution(self) -> None:
        """Opt-in live smoke test verifying an active local Ollama or cloud OpenAI slot."""
        models_catalog, _err = load_catalog_payload(Path("catalogs/models.json"))
        assert models_catalog is not None
        secrets_catalog = json.loads(Path("catalogs/secrets.json").read_text(encoding="utf-8"))
        slot_id = os.environ.get("MPROVENAI_LIVE_MODEL_SLOT", "local_ollama_qwen3_8_27b").strip()
        upstream = os.environ.get("MPROVENAI_LIVE_UPSTREAM_MODEL", "").strip() or None
        endpoint = os.environ.get("MPROVENAI_LIVE_ENDPOINT_URL", "").strip() or None
        health_path = os.environ.get("MPROVENAI_LIVE_HEALTH_PATH", "").strip() or None
        secret_ref = os.environ.get("MPROVENAI_LIVE_SECRET_REF", "").strip() or None
        by_id = {entry["model_id"]: entry for entry in models_catalog["models"]}
        self.assertIn(slot_id, by_id)

        slot_entry = by_id[slot_id]
        resolver = build_default_secret_resolver_registry(secrets_catalog=secrets_catalog)
        needs_secret = bool(secret_ref or slot_entry.get("secret_ref"))
        probe_report = verify_guided_model_onboarding(
            slot_entry,
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            secret_resolver=resolver if needs_secret else None,
            probe_secret=needs_secret,
            endpoint_url_override=endpoint,
            upstream_model_override=upstream,
            secret_ref_override=secret_ref,
            probe_endpoint=True,
            health_path=health_path,
        )
        self.assertTrue(probe_report["ready"], probe_report["guidance"])

        discovered = (
            probe_report["endpoint_probe"].get("discovered_models", [])
            if isinstance(probe_report.get("endpoint_probe"), Mapping)
            else []
        )
        effective_upstream = upstream or (str(discovered[0]) if discovered else None)
        slot_tier = str(slot_entry.get("delegation_tier", "")).strip()
        smoke_goal: dict[str, Any] = {
            "complexity": "standard" if slot_tier == "standard_balanced" else "minimal",
        }
        if slot_tier:
            smoke_goal["delegation_tier"] = slot_tier

        handler = build_live_execution_handler(
            models_catalog,
            secrets_catalog=secrets_catalog,
            secret_resolver=resolver,
            default_candidate_model_ids=[slot_id],
            output_schema=load_schema(STEP_DECISION_SCHEMA_PATH),
            endpoint_url_overrides={slot_id: endpoint} if endpoint else None,
            upstream_model_overrides={slot_id: effective_upstream} if effective_upstream else None,
            secret_ref_overrides={slot_id: secret_ref} if secret_ref else None,
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger_path = Path(tmp_dir) / "live_smoke.json"
            result = run_step(
                ledger_path=ledger_path,
                skill_names=(),
                handler=handler,
                goal=smoke_goal,
                allow_planned_models=True,
                require_model_slot=True,
            )
            self.assertEqual(result["status"], "committed", result)
            self.assertTrue(load_state(ledger_path)["phase"])


if __name__ == "__main__":
    unittest.main()
