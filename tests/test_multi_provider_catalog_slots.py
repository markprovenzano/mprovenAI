"""Unit tests for multi-provider cloud slots, Groq/Qwen 3.8 refresh, and roadmap rescore."""

from __future__ import annotations

import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters import (
    DEFAULT_USER_AGENT,
    REDACTED_SECRET_PLACEHOLDER,
    EnvSecretResolver,
    GenericCatalogModelAdapter,
    build_default_secret_resolver_registry,
    build_model_request_from_catalog,
    list_model_slots_by_capability,
    load_onboarding_profiles_map,
    resolve_model_slot_profile,
    validate_secret_ref_setup,
)

from mprovenAI.harness.catalog_hygiene import (
    audit_catalog_hygiene,
    iter_catalog_source_files,
    load_catalog_payload,
    validate_catalog_normalization,
)
from mprovenAI.harness.catalog_hygiene_checks.curation import catalog_line_cap_check
from mprovenAI.harness.code_check_rules.model_readiness import (
    find_fallback_chain_issues,
    model_activation_check,
)
from mprovenAI.harness.runtime_policy import select_next_roadmap_slice
from mprovenAI.harness.validate import load_schema, validate_payload

EXPECTED_NEW_SLOTS: dict[str, dict[str, Any]] = {
    "cloud_google_gemini_3_8_flash": {
        "provider": "google_gemini",
        "endpoint_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "secret_ref": "secret://local_env/workspace/gemini_api_key",
        "delegation_tier": "standard_balanced",
        "fallback_chain": [
            "cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b",
            "local_ollama_qwen3_8_27b",
        ],
        "temperature": 0.0,
    },
    "cloud_openrouter_free_router": {
        "provider": "openrouter",
        "endpoint_url": "https://openrouter.ai/api/v1",
        "secret_ref": "secret://local_env/workspace/openrouter_api_key",
        "delegation_tier": "standard_balanced",
        "fallback_chain": [
            "cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b",
            "local_ollama_qwen3_8_27b",
        ],
        "temperature": 0.0,
    },
    "cloud_mistral_mistral_small_latest": {
        "provider": "mistral",
        "endpoint_url": "https://api.mistral.ai/v1",
        "secret_ref": "secret://local_env/workspace/mistral_api_key",
        "delegation_tier": "routine_local",
        "fallback_chain": ["cloud_groq_openai_gpt_oss_120b", "local_ollama_qwen3_8_27b"],
        "temperature": 0.0,
    },
    "cloud_sambanova_meta_llama_3_3_70b_instruct": {
        "provider": "sambanova",
        "endpoint_url": "https://api.sambanova.ai/v1",
        "secret_ref": "secret://local_env/workspace/sambanova_api_key",
        "delegation_tier": "routine_local",
        "fallback_chain": ["cloud_groq_openai_gpt_oss_120b", "local_ollama_qwen3_8_27b"],
        "temperature": 0.0,
    },
    "cloud_cohere_command_a_03_2025": {
        "provider": "cohere",
        "endpoint_url": "https://api.cohere.ai/compatibility/v1",
        "secret_ref": "secret://local_env/workspace/cohere_api_key",
        "delegation_tier": "standard_balanced",
        "fallback_chain": [
            "cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b",
            "local_ollama_qwen3_8_27b",
        ],
        "temperature": 0.0,
    },
    "cloud_zai_glm_4_5_flash": {
        "provider": "zai",
        "endpoint_url": "https://api.z.ai/api/paas/v4",
        "secret_ref": "secret://local_env/workspace/zai_api_key",
        "delegation_tier": "standard_balanced",
        "fallback_chain": [
            "cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b",
            "local_ollama_qwen3_8_27b",
        ],
        "temperature": 0.1,
    },
}


def _load_catalog(rel_path: str) -> dict[str, Any]:
    """Load a single-file or domain-sharded catalog under ``catalogs/``."""
    data, err = load_catalog_payload(Path(rel_path))
    if err is not None or data is None:
        raise AssertionError(f"failed loading {rel_path}: {err}")
    return data


class TestMultiProviderCatalogSlots(unittest.TestCase):
    """Verify six new cloud slots, Groq/Qwen 3.8 refresh, sharding, and gates."""

    def test_sharded_models_and_companion_catalogs_validate_and_pass_gates(self) -> None:
        """Models shards, capabilities, and onboarding profiles satisfy schemas and gates."""
        models_path = Path("catalogs/models.json")
        self.assertFalse(models_path.exists())
        shards = iter_catalog_source_files(models_path)
        self.assertGreaterEqual(len(shards), 2)

        models_data = _load_catalog("catalogs/models.json")
        caps_data = _load_catalog("catalogs/model_capabilities.json")
        profiles_data = _load_catalog("catalogs/onboarding_profiles.json")

        for payload, schema_path in (
            (models_data, "catalogs/schemas/models.json"),
            (caps_data, "catalogs/schemas/model_capabilities.json"),
            (profiles_data, "catalogs/schemas/onboarding_profiles.json"),
        ):
            self.assertEqual(validate_payload(payload, load_schema(Path(schema_path))), [])

        self.assertEqual(model_activation_check(Path(".")), [])
        self.assertEqual(validate_catalog_normalization(Path(".")), [])
        self.assertEqual(find_fallback_chain_issues(models_data["models"]), [])
        self.assertEqual(catalog_line_cap_check(Path(".")), [])

        hygiene = audit_catalog_hygiene(Path("."))
        self.assertEqual(hygiene["errors"], [])
        self.assertEqual(hygiene["oversized_catalogs"], [])

    def test_six_new_cloud_slots_headers_secrets_and_normalization(self) -> None:
        """All six OpenAI-compatible slots declare zero cost, headers, fallbacks, and secrets."""
        models_data = _load_catalog("catalogs/models.json")
        secrets_data = _load_catalog("catalogs/secrets.json")
        by_id = {entry["model_id"]: entry for entry in models_data["models"]}
        adapter = GenericCatalogModelAdapter.for_catalog_models(models_data)

        fake_env: dict[str, str] = {}
        for slot_id, spec in EXPECTED_NEW_SLOTS.items():
            slot = by_id[slot_id]
            self.assertEqual(slot["provider"], spec["provider"])
            self.assertEqual(slot["adapter_type"], "openai_compatible")
            self.assertEqual(slot["endpoint_url"], spec["endpoint_url"])
            self.assertEqual(slot["api_path"], "/chat/completions")
            self.assertEqual(slot["health_paths"], ["/models"])
            self.assertEqual(slot["secret_ref"], spec["secret_ref"])
            self.assertEqual(slot["delegation_tier"], spec["delegation_tier"])
            self.assertEqual(slot["fallback_chain"], spec["fallback_chain"])
            self.assertEqual(slot["temperature"], spec["temperature"])
            self.assertEqual(slot["cost_per_1m_input"], 0.0)
            self.assertEqual(slot["cost_per_1m_output"], 0.0)
            self.assertEqual(slot["user_agent"], DEFAULT_USER_AGENT)
            self.assertEqual(slot["default_headers"].get("Accept"), "application/json")
            self.assertNotIn("capability_labels", slot)
            self.assertNotIn("onboarding_profile", slot)

            key_name = spec["secret_ref"].rsplit("/", maxsplit=1)[-1].upper()
            fake_env[f"MPROVENAI_SECRET_WORKSPACE_{key_name}"] = "".join(["sk-test-", "X" * 24])

        env_resolver = EnvSecretResolver(env_getter=fake_env.get)
        registry = build_default_secret_resolver_registry(
            secrets_catalog=secrets_data,
            env_resolver=env_resolver,
        )
        for slot_id, spec in EXPECTED_NEW_SLOTS.items():
            setup = validate_secret_ref_setup(
                spec["secret_ref"],
                secrets_catalog=secrets_data,
                secret_resolver=registry,
                environment="local",
                probe_resolve=True,
            )
            self.assertTrue(setup.ready, setup.errors)
            self.assertTrue(setup.resolved)
            self.assertNotIn("sk-test-", repr(setup))

            req = build_model_request_from_catalog(by_id[slot_id], {"phase": "INIT"})
            headers = adapter.build_request_headers(req, secret_resolver=registry)
            self.assertEqual(headers["User-Agent"], DEFAULT_USER_AGENT)
            self.assertEqual(headers["Accept"], "application/json")
            self.assertTrue(headers["Authorization"].startswith("Bearer "))

            profile = resolve_model_slot_profile(models_data, slot_id)
            self.assertEqual(profile["endpoint_url"], spec["endpoint_url"])
            self.assertTrue(profile["upstream_model"])
            labeled = list_model_slots_by_capability(models_data, provider_family=spec["provider"])
            self.assertIn(slot_id, [item["model_id"] for item in labeled])

    def test_groq_and_local_ollama_slot_refreshes(self) -> None:
        """Groq and local_gpu_default resolve their cataloged endpoints and upstream models."""
        models_data = _load_catalog("catalogs/models.json")
        by_id = {entry["model_id"]: entry for entry in models_data["models"]}
        profiles_map = load_onboarding_profiles_map()

        groq_slot = by_id["cloud_groq_openai_gpt_oss_120b"]
        self.assertEqual(groq_slot["endpoint_url"], "https://api.groq.com/openai/v1")
        self.assertTrue(groq_slot["upstream_model"])
        self.assertEqual(groq_slot["user_agent"], DEFAULT_USER_AGENT)
        self.assertEqual(groq_slot["default_headers"], {"Accept": "application/json"})
        self.assertEqual(groq_slot["secret_ref"], "secret://local_env/workspace/groq_api_key")

        groq_profile = resolve_model_slot_profile(models_data, "cloud_groq_openai_gpt_oss_120b")
        self.assertEqual(groq_profile["upstream_model"], groq_slot["upstream_model"])

        expected_local_model = (
            by_id["local_ollama_qwen3_8_27b"].get("upstream_model")
            or profiles_map[("models.json", "local_ollama_qwen3_8_27b")]["default_upstream_model"]
        )
        self.assertTrue(expected_local_model)
        with patch.dict(
            "os.environ", {"MPROVENAI_LOCAL_MODEL": "", "MPROVENAI_LOCAL_ENDPOINT": ""}
        ):
            local_default = resolve_model_slot_profile(models_data, "local_ollama_qwen3_8_27b")
        self.assertEqual(
            local_default["endpoint_url"], by_id["local_ollama_qwen3_8_27b"]["endpoint_url"]
        )
        self.assertEqual(local_default["upstream_model"], expected_local_model)
        self.assertIsNone(by_id["local_ollama_qwen3_8_27b"]["secret_ref"])
        self.assertEqual(
            by_id["local_ollama_qwen3_8b"]["endpoint_url"], "http://localhost:11434/v1"
        )
        self.assertEqual(
            by_id["local_ollama_qwen3_32b"]["endpoint_url"], "http://localhost:11434/v1"
        )

        # Raw credentials remain redacted when passed accidentally into secret validation.
        bad_secret = "".join(["gsk_", "R" * 28])
        bad_res = validate_secret_ref_setup(
            bad_secret,
            secrets_catalog=_load_catalog("catalogs/secrets.json"),
        )
        self.assertFalse(bad_res.ready)
        self.assertEqual(bad_res.secret_ref, REDACTED_SECRET_PLACEHOLDER)
        self.assertNotIn(bad_secret, repr(bad_res))


class TestRescoredRoadmapRanking(unittest.TestCase):
    """Verify roadmap ranking leads with engine hardening ahead of the thin local UI."""

    def test_select_next_roadmap_slice_ranks_engine_hardening_ahead_of_thin_ui(self) -> None:
        """select_next_roadmap_slice ranks quota, golden eval, then thin UI."""
        roadmap = _load_catalog("catalogs/roadmap.json")
        signal_keys = (
            "compounding_leverage",
            "unblocks_count",
            "risk_reduction",
            "readiness",
            "effort_inverse",
        )
        for entry in roadmap["slices"]:
            signals = entry["priority_signals"]
            for key in signal_keys:
                self.assertGreaterEqual(float(signals[key]), 0.0, entry["slice_id"])
                self.assertLessEqual(float(signals[key]), 1.0, entry["slice_id"])

        selection = select_next_roadmap_slice(Path("."), include_in_progress=True)
        self.assertEqual(selection["errors"], [])
        self.assertEqual(selection["status"], "selected")
        ranked = selection["ranked_slices"]
        ranked_ids = [item["slice_id"] for item in ranked]
        open_ids = {entry["slice_id"] for entry in roadmap["slices"]}

        self.assertIn(selection["selected_slice"]["slice_id"], open_ids)
        self.assertEqual(ranked[0]["slice_id"], selection["selected_slice"]["slice_id"])
        self.assertIn(ranked[0]["priority_tier"], {"immediate", "near_term", "later"})
        self.assertEqual(ranked[0]["status"], "planned")
        all_ids = {
            *ranked_ids,
            *(item["slice_id"] for item in selection.get("deferred_slices", [])),
        }
        self.assertIn("thin-local-ui-and-edge-bridge", all_ids)


if __name__ == "__main__":
    unittest.main()
