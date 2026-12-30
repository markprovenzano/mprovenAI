"""Unit tests for Groq/Cloudflare headers, capability labels, and the model-check utility."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
from collections.abc import Mapping
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters import (
    DEFAULT_USER_AGENT,
    REDACTED_SECRET_PLACEHOLDER,
    EnvSecretResolver,
    GenericCatalogModelAdapter,
    HttpTransportResponse,
    build_default_secret_resolver_registry,
    build_model_request_from_catalog,
    classify_http_status_error,
    list_model_slots_by_capability,
    load_onboarding_profiles_map,
    merge_http_headers,
    resolve_model_slot_profile,
    run_drafter_and_checker,
    run_model_check,
    urllib_http_get_probe,
    urllib_http_transport,
    verify_guided_model_onboarding,
)
from adapters.model_check import main as model_check_cli_main

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    module_boundary_check,
    static_security_scan,
)
from mprovenAI.harness.onboarding import draft_planned_candidate_batch


def _load_json(path: str) -> dict[str, Any]:
    data, err = load_catalog_payload(Path(path))
    if err is not None or data is None:
        raise AssertionError(f"failed to load catalog {path}: {err}")
    return data


def _catalog_sha256_snapshot() -> dict[str, str]:
    """Capture SHA-256 digests of all JSON files under catalogs/ to verify zero mutation."""
    return {
        str(p): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(Path("catalogs").rglob("*.json"))
    }


class _CapturingUrllibResponse:
    """Minimal context-manager stand-in for stdlib ``urllib.request.urlopen``."""

    def __init__(self, body: str, status: int = 200) -> None:
        self._body = body.encode("utf-8")
        self.status = status
        self.headers = {"Content-Type": "application/json"}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _CapturingUrllibResponse:
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        return None


class TestGroqAndCloudflareTransportHeaders(unittest.TestCase):
    """Verify configurable headers, non-urllib User-Agent defaults, and 403 1010 guidance."""

    def test_merge_http_headers_and_urllib_requests_supply_explicit_user_agent(self) -> None:
        """GET probes and POST calls send an explicit non-urllib User-Agent and honor overrides."""
        merged_default = merge_http_headers({"accept": "application/json"})
        self.assertEqual(merged_default["User-Agent"], DEFAULT_USER_AGENT)
        self.assertNotIn("Python-urllib", merged_default["User-Agent"])

        merged_override = merge_http_headers(
            {"user-agent": "catalog-agent/1.0", "X-Trace": "a"},
            {"User-Agent": "caller-agent/2.0", "x-trace": "b"},
        )
        self.assertEqual(merged_override["User-Agent"], "caller-agent/2.0")
        self.assertNotIn("user-agent", merged_override)
        self.assertEqual(merged_override["x-trace"], "b")
        self.assertNotIn("X-Trace", merged_override)

        seen_requests: list[Any] = []

        def fake_urlopen(req: Any, timeout: int = 5) -> _CapturingUrllibResponse:
            _ = timeout
            seen_requests.append(req)
            return _CapturingUrllibResponse('{"data": [{"id": "llama-3.3-70b-versatile"}]}', 200)

        with patch("adapters.transport.urllib_request.urlopen", side_effect=fake_urlopen):
            get_resp = urllib_http_get_probe("https://api.groq.com/openai/v1/models", {}, 5)
            post_resp = urllib_http_transport(
                "https://api.groq.com/openai/v1/chat/completions",
                {"Content-Type": "application/json", "X-Custom-Client": "mproven"},
                b"{}",
                5,
            )
            custom_resp = urllib_http_get_probe(
                "https://api.groq.com/openai/v1/models",
                {"User-Agent": "CustomClient/3.0"},
                5,
            )

        self.assertEqual(get_resp.status_code, 200)
        self.assertEqual(post_resp.status_code, 200)
        self.assertEqual(custom_resp.status_code, 200)
        self.assertEqual(seen_requests[0].get_header("User-agent"), DEFAULT_USER_AGENT)
        self.assertEqual(seen_requests[1].get_header("User-agent"), DEFAULT_USER_AGENT)
        self.assertEqual(seen_requests[1].get_header("X-custom-client"), "mproven")
        self.assertEqual(seen_requests[2].get_header("User-agent"), "CustomClient/3.0")

    def test_groq_probe_and_chat_headers_handle_cloudflare_1010_and_redact_secrets(self) -> None:
        """Groq slot probes send User-Agent/headers and surface clear redacted 403 1010 guidance."""
        models_catalog = _load_json("catalogs/models.json")
        secrets_catalog = _load_json("catalogs/secrets.json")
        by_id = {entry["model_id"]: entry for entry in models_catalog["models"]}
        groq_slot = by_id["cloud_groq_openai_gpt_oss_120b"]
        groq_key = "".join(["gsk_", "K" * 28])

        registry = build_default_secret_resolver_registry(
            secrets_catalog=secrets_catalog,
            env_resolver=EnvSecretResolver(
                env_getter={"MPROVENAI_SECRET_WORKSPACE_GROQ_API_KEY": groq_key}.get
            ),
        )

        seen_probes: list[dict[str, Any]] = []

        def cloudflare_enforcing_probe(
            url: str, headers: Mapping[str, str], _timeout: int
        ) -> HttpTransportResponse:
            seen_probes.append({"url": url, "headers": dict(headers)})
            ua = headers.get("User-Agent", "")
            if not ua or "Python-urllib" in ua or "blocked-ua" in ua:
                return HttpTransportResponse(
                    status_code=403,
                    body=f"error code: 1010 (ref {groq_key})",
                    headers={},
                    latency_ms=12,
                )
            return HttpTransportResponse(
                status_code=200,
                body=json.dumps({"data": [{"id": "llama-3.3-70b-versatile"}]}),
                headers={},
                latency_ms=19,
            )

        # 1. Default Groq slot succeeds with explicit catalog User-Agent and zero URL overrides.
        ok_report = verify_guided_model_onboarding(
            groq_slot,
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            secret_resolver=registry,
            probe_secret=True,
            probe_endpoint=True,
            extra_headers={"X-Run-Tag": "groq-smoke"},
            probe_transport=cloudflare_enforcing_probe,
        )
        self.assertTrue(ok_report["ready"], ok_report["issues"])
        self.assertEqual(seen_probes[-1]["url"], "https://api.groq.com/openai/v1/models")
        self.assertEqual(seen_probes[-1]["headers"]["User-Agent"], DEFAULT_USER_AGENT)
        self.assertEqual(seen_probes[-1]["headers"]["X-Run-Tag"], "groq-smoke")
        self.assertEqual(seen_probes[-1]["headers"]["Authorization"], f"Bearer {groq_key}")
        self.assertNotIn(groq_key, repr(ok_report))

        # 2. Simulated Cloudflare Error 1010 surfaces clear User-Agent guidance and redacts secret.
        blocked_report = verify_guided_model_onboarding(
            groq_slot,
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            secret_resolver=registry,
            probe_endpoint=True,
            user_agent="blocked-ua/0.0",
            probe_transport=cloudflare_enforcing_probe,
        )
        self.assertFalse(blocked_report["ready"])
        assert blocked_report["endpoint_probe"] is not None
        self.assertEqual(blocked_report["endpoint_probe"]["status_code"], 403)
        self.assertIn("Cloudflare Error 1010", blocked_report["endpoint_probe"]["guidance"])
        self.assertIn("user_agent", blocked_report["endpoint_probe"]["guidance"])
        self.assertNotIn(groq_key, repr(blocked_report))
        self.assertIn(REDACTED_SECRET_PLACEHOLDER, repr(blocked_report))

        # 3. Chat completion request headers merge catalog + caller headers with edge auth.
        adapter = GenericCatalogModelAdapter.for_catalog_models(models_catalog)
        req = build_model_request_from_catalog(
            groq_slot,
            {"phase": "INIT"},
            extra_headers={"X-Client-Mode": "drafter"},
        )
        req_headers = adapter.build_request_headers(req, secret_resolver=registry)
        self.assertEqual(req_headers["User-Agent"], DEFAULT_USER_AGENT)
        self.assertEqual(req_headers["X-Client-Mode"], "drafter")
        self.assertEqual(req_headers["Authorization"], f"Bearer {groq_key}")

        # 4. classify_http_status_error recognizes HTTP 403 Cloudflare 1010 vs standard 401.
        waf_err = classify_http_status_error(
            403,
            model_id="cloud_groq_openai_gpt_oss_120b",
            safe_detail="error code: 1010",
        )
        self.assertFalse(waf_err.retryable)
        self.assertIn("Cloudflare Error 1010", waf_err.plain_english_guidance)
        auth_err = classify_http_status_error(
            401,
            model_id="cloud_groq_openai_gpt_oss_120b",
            safe_detail="invalid api key",
        )
        self.assertIn("Authentication failed", auth_err.plain_english_guidance)


class TestCapabilityLabelsAndModelCheckUtility(unittest.TestCase):
    """Verify capability_labels filtering, clean slot defaults, and read-only model checks."""

    def test_capability_labels_filtering_slot_defaults_and_candidate_drafting(self) -> None:
        """Catalog slots expose capability_labels and clean defaults across Ollama, NIM, Groq."""
        before_hashes = _catalog_sha256_snapshot()
        models_catalog = _load_json("catalogs/models.json")

        # Core catalogs/models.json omits inline capability_labels and onboarding_profile;
        # normalized labels resolve seamlessly via catalogs/model_capabilities.json.
        for entry in models_catalog["models"]:
            self.assertNotIn("capability_labels", entry, entry["model_id"])
            self.assertNotIn("onboarding_profile", entry, entry["model_id"])
        all_labeled = list_model_slots_by_capability(models_catalog)
        self.assertEqual(len(all_labeled), len(models_catalog["models"]))
        for item in all_labeled:
            self.assertTrue(item["capability_labels"]["workflow_roles"], item["model_id"])

        checkers = list_model_slots_by_capability(models_catalog, workflow_role="mismatch_checker")
        checker_ids = {item["model_id"] for item in checkers}
        self.assertTrue(
            {
                "local_ollama_qwen3_32b",
                "cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b",
                "cloud_groq_openai_gpt_oss_120b",
            }.issubset(checker_ids)
        )

        groq_slots = list_model_slots_by_capability(models_catalog, provider_family="groq")
        self.assertIn("cloud_groq_openai_gpt_oss_120b", [item["model_id"] for item in groq_slots])
        nim_slots = list_model_slots_by_capability(models_catalog, provider_family="nvidia_nim")
        self.assertTrue(
            {
                "cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b",
                "cloud_nvidia_nim_minimax_m3_1_flash",
                "cloud_nvidia_nim_nemotron_3_5_lightning_30b_a3b",
            }.issubset({item["model_id"] for item in nim_slots})
        )

        # Resolving defaults removes manual override ceremony across Ollama, NIM, and Groq.
        by_id = {entry["model_id"]: entry for entry in models_catalog["models"]}
        profiles_map = load_onboarding_profiles_map()
        expected_local_model = (
            by_id["local_ollama_qwen3_8_27b"].get("upstream_model")
            or profiles_map[("models.json", "local_ollama_qwen3_8_27b")]["default_upstream_model"]
        )
        self.assertTrue(expected_local_model)
        with patch.dict(
            "os.environ", {"MPROVENAI_LOCAL_MODEL": "", "MPROVENAI_LOCAL_ENDPOINT": ""}
        ):
            ollama_profile = resolve_model_slot_profile(models_catalog, "local_ollama_qwen3_8_27b")
        self.assertEqual(
            ollama_profile["endpoint_url"], by_id["local_ollama_qwen3_8_27b"]["endpoint_url"]
        )
        self.assertEqual(ollama_profile["upstream_model"], expected_local_model)

        nim_profile = resolve_model_slot_profile(
            models_catalog, "cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b"
        )
        self.assertEqual(
            nim_profile["endpoint_url"],
            by_id["cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b"]["endpoint_url"],
        )
        self.assertEqual(
            nim_profile["upstream_model"],
            by_id["cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b"]["upstream_model"],
        )

        groq_profile = resolve_model_slot_profile(models_catalog, "cloud_groq_openai_gpt_oss_120b")
        self.assertEqual(
            groq_profile["endpoint_url"], by_id["cloud_groq_openai_gpt_oss_120b"]["endpoint_url"]
        )
        self.assertEqual(
            groq_profile["upstream_model"],
            by_id["cloud_groq_openai_gpt_oss_120b"]["upstream_model"],
        )

        with self.assertRaises(KeyError):
            resolve_model_slot_profile(models_catalog, "unknown_slot_id")

        # Planned candidate batch onboarding accepts capability_labels and user_agent cleanly.
        staged = draft_planned_candidate_batch(
            [
                {
                    "preset_id": "cloud_routed_model",
                    "user_inputs": {
                        "model_id": "cloud_groq_candidate_checker",
                        "endpoint_url": "https://api.groq.com/openai/v1",
                        "upstream_model": "llama-3.3-70b-versatile",
                        "secret_adapter_id": "local_env",
                        "secret_scope": "workspace",
                        "secret_key_name": "groq_api_key",
                        "user_agent": "mprovenAI/0.1.0 (candidate-test)",
                        "capability_labels": {
                            "runtime_class": "cloud_openai_compatible",
                            "provider_family": "groq",
                            "workflow_roles": ["drafter", "mismatch_checker"],
                            "strengths": ["low_latency", "mismatch_detection"],
                            "speed_tier": "ultra_fast",
                            "cost_profile": "free_tier_or_low_cost",
                        },
                        "description": "Staged Groq mismatch-checker candidate slot.",
                    },
                }
            ]
        )
        self.assertEqual(staged["status"], "validated", staged["errors"])
        self.assertIs(staged["catalogs_mutated"], False)
        self.assertEqual(_catalog_sha256_snapshot(), before_hashes)

    def test_model_check_helper_runs_drafter_and_mismatch_checker_without_mutating_catalogs(  # noqa: PLR0915
        self,
    ) -> None:
        """Model-check runs across Ollama, NIM, and Groq save redacted JSON outside catalogs/."""
        before_hashes = _catalog_sha256_snapshot()
        models_catalog = _load_json("catalogs/models.json")
        secrets_catalog = _load_json("catalogs/secrets.json")

        nim_key = "".join(["nvapi-", "M" * 28])
        groq_key = "".join(["gsk_", "C" * 28])
        registry = build_default_secret_resolver_registry(
            secrets_catalog=secrets_catalog,
            env_resolver=EnvSecretResolver(
                env_getter={
                    "MPROVENAI_SECRET_WORKSPACE_NVIDIA_NIM_API_KEY": nim_key,
                    "MPROVENAI_SECRET_WORKSPACE_GROQ_API_KEY": groq_key,
                }.get
            ),
        )

        recorded_calls: list[dict[str, Any]] = []

        def fake_transport(
            url: str,
            headers: Mapping[str, str],
            body: bytes,
            _timeout: int,
        ) -> HttpTransportResponse:
            decoded = json.loads(body.decode("utf-8"))
            recorded_calls.append({"url": url, "headers": dict(headers), "payload": decoded})
            if "api.groq.com" in url:
                content = json.dumps(
                    {
                        "draft": f"Groq concise draft (redacted ref {groq_key})",
                        "ready": True,
                    }
                )
            elif "integrate.api.nvidia.com" in url:
                content = "Checked draft cleanly: zero factual mismatches detected."
            else:
                content = "Local Ollama draft ready."
            return HttpTransportResponse(
                status_code=200,
                body=json.dumps(
                    {
                        "choices": [{"message": {"content": content}}],
                        "usage": {"prompt_tokens": 64, "completion_tokens": 28},
                    }
                ),
                headers={"Content-Type": "application/json"},
                latency_ms=22,
            )

        def fake_probe(
            _url: str, headers: Mapping[str, str], _timeout: int
        ) -> HttpTransportResponse:
            return HttpTransportResponse(
                status_code=200,
                body=json.dumps({"data": [{"id": "ready-model"}]}),
                headers={"X-Seen-UA": headers.get("User-Agent", "")},
                latency_ms=9,
            )

        with tempfile.TemporaryDirectory() as tmp_dir:
            report_file = Path(tmp_dir) / "drafter_vs_checker.json"

            # 1. Local Ollama check runs cleanly with zero overrides and zero auth headers.
            by_id = {entry["model_id"]: entry for entry in models_catalog["models"]}
            expected_local_model = (
                by_id["local_ollama_qwen3_8_27b"].get("upstream_model")
                or load_onboarding_profiles_map()[("models.json", "local_ollama_qwen3_8_27b")][
                    "default_upstream_model"
                ]
            )
            with patch.dict(
                "os.environ", {"MPROVENAI_LOCAL_MODEL": "", "MPROVENAI_LOCAL_ENDPOINT": ""}
            ):
                ollama_res = run_model_check(
                    "local_ollama_qwen3_8_27b",
                    "Summarize the input cleanly.",
                    "Slice 5.8.8 adds configurable transport headers.",
                    models_catalog=models_catalog,
                    secrets_catalog=secrets_catalog,
                    secret_resolver=registry,
                    probe_first=True,
                    http_transport=fake_transport,
                    probe_transport=fake_probe,
                )
            self.assertEqual(ollama_res["status"], "ok", ollama_res)
            self.assertEqual(ollama_res["upstream_model"], expected_local_model)
            self.assertEqual(ollama_res["output_text"], "Local Ollama draft ready.")
            self.assertIs(ollama_res["catalogs_mutated"], False)
            self.assertNotIn("Authorization", recorded_calls[-1]["headers"])
            self.assertEqual(recorded_calls[-1]["headers"]["User-Agent"], DEFAULT_USER_AGENT)

            # 2. Combined Groq drafter + NVIDIA NIM mismatch_checker run saves redacted JSON.
            combined = run_drafter_and_checker(
                "cloud_groq_openai_gpt_oss_120b",
                "cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b",
                "Draft one affirmative status summary.",
                "Input facts: User-Agent defaults prevent Cloudflare 1010.",
                models_catalog=models_catalog,
                secrets_catalog=secrets_catalog,
                secret_resolver=registry,
                probe_first=True,
                output_path=report_file,
                http_transport=fake_transport,
                probe_transport=fake_probe,
            )
            self.assertEqual(combined["status"], "ok", combined)
            self.assertEqual(combined["drafter"]["model_id"], "cloud_groq_openai_gpt_oss_120b")
            self.assertEqual(
                combined["mismatch_checker"]["model_id"],
                "cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b",
            )
            self.assertIsNotNone(combined["drafter"]["parsed_json"])
            self.assertIn(REDACTED_SECRET_PLACEHOLDER, combined["drafter"]["output_text"])
            self.assertNotIn(groq_key, repr(combined))
            self.assertNotIn(nim_key, repr(combined))
            self.assertTrue(report_file.is_file())
            saved_text = report_file.read_text(encoding="utf-8")
            self.assertNotIn(groq_key, saved_text)
            self.assertNotIn(nim_key, saved_text)

            # 3. Attempting to save output inside catalogs/ is blocked deterministically.
            with self.assertRaises(ValueError):
                run_model_check(
                    "local_ollama_qwen3_8_27b",
                    "Prompt",
                    models_catalog=models_catalog,
                    secrets_catalog=secrets_catalog,
                    secret_resolver=registry,
                    output_path=Path("catalogs") / "accidental_output.json",
                    http_transport=fake_transport,
                )

            # 4. Missing external secret surfaces a clean structured error report (zero crash).
            empty_registry = build_default_secret_resolver_registry(
                secrets_catalog=secrets_catalog,
                env_resolver=EnvSecretResolver(env_getter=lambda _k: None),
            )
            missing_key_res = run_model_check(
                "cloud_groq_openai_gpt_oss_120b",
                "Summarize input.",
                models_catalog=models_catalog,
                secrets_catalog=secrets_catalog,
                secret_resolver=empty_registry,
                http_transport=fake_transport,
            )
            self.assertEqual(missing_key_res["status"], "error")
            self.assertIsNotNone(missing_key_res["error"])
            self.assertIn("secret://", missing_key_res["guidance"])

            # 5. CLI --list-slots prints filtered capability slots cleanly without mutating disk.
            stdout_buf = io.StringIO()
            with redirect_stdout(stdout_buf):
                exit_code = model_check_cli_main(["--list-slots", "--role", "mismatch_checker"])
            self.assertEqual(exit_code, 0)
            cli_payload = json.loads(stdout_buf.getvalue())
            self.assertEqual(cli_payload["status"], "ok")
            self.assertIs(cli_payload["catalogs_mutated"], False)
            cli_ids = {item["model_id"] for item in cli_payload["slots"]}
            self.assertIn("cloud_groq_openai_gpt_oss_120b", cli_ids)
            self.assertIn("cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b", cli_ids)

        self.assertEqual(_catalog_sha256_snapshot(), before_hashes)

    def test_boundaries_complexity_and_static_security_invariants_hold(self) -> None:
        """Projection purity, adapter isolation, complexity <= 10, and security scan pass."""
        py_files = sorted([*Path("src/mprovenAI").rglob("*.py"), *Path("adapters").rglob("*.py")])
        self.assertEqual(module_boundary_check(), [])
        self.assertEqual(complexity_cap_check(py_files, max_complexity=10), [])
        self.assertEqual(static_security_scan(py_files), [])


if __name__ == "__main__":
    unittest.main()
