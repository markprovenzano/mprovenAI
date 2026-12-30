"""Unit tests for catalog normalization, centralized onboarding separation, and gate checks."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters import (
    EnvSecretResolver,
    list_model_slots_by_capability,
    list_secret_backend_options,
    load_model_capabilities_map,
    load_onboarding_profiles_map,
    resolve_model_slot_profile,
    validate_secret_ref_setup,
    verify_guided_secret_onboarding,
)

from mprovenAI.harness.catalog_hygiene import (
    iter_catalog_source_files,
    load_catalog_payload,
    validate_catalog_entry_onboarding,
    validate_catalog_normalization,
)
from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    module_boundary_check,
    static_security_scan,
)
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.onboarding import (
    MODEL_CAPABILITIES_CATALOG_PATH,
    MODEL_CAPABILITIES_SCHEMA_PATH,
    ONBOARDING_PROFILES_CATALOG_PATH,
    ONBOARDING_PROFILES_SCHEMA_PATH,
    draft_planned_candidate_batch,
)
from mprovenAI.harness.run_gates import check_catalog_integrity, run_gates_from_catalog
from mprovenAI.harness.validate import load_schema, validate_payload


def _load_json(path: Path | str) -> dict[str, Any]:
    data, err = load_catalog_payload(Path(path))
    if err is not None or data is None:
        raise AssertionError(f"failed to load catalog {path}: {err}")
    return data


def _copy_catalogs_tree(dest_root: Path) -> None:
    """Copy the repository catalogs/ tree into a temporary directory for mutation tests."""
    shutil.copytree(Path("catalogs"), dest_root / "catalogs")


class TestCatalogNormalizationAndOnboardingSplit(unittest.TestCase):
    """Verify lean normalized entity catalogs, centralized onboarding, and NIM model update."""

    def test_companion_catalogs_validate_strictly_with_positive_framing_and_nim_update(
        self,
    ) -> None:
        """model_capabilities.json and onboarding_profiles.json pass strict schemas and framing."""
        for cat_path, schema_path in (
            (MODEL_CAPABILITIES_CATALOG_PATH, MODEL_CAPABILITIES_SCHEMA_PATH),
            (ONBOARDING_PROFILES_CATALOG_PATH, ONBOARDING_PROFILES_SCHEMA_PATH),
        ):
            schema_text = schema_path.read_text(encoding="utf-8")
            self.assertEqual(negative_framing_detector(schema_text), [], str(schema_path))
            self.assertEqual(stateful_drift_detector(schema_text), [], str(schema_path))
            source_files = iter_catalog_source_files(cat_path)
            self.assertTrue(source_files, str(cat_path))
            for src in source_files:
                src_text = src.read_text(encoding="utf-8")
                self.assertEqual(negative_framing_detector(src_text), [], str(src))
                self.assertEqual(stateful_drift_detector(src_text), [], str(src))
            schema = load_schema(schema_path)
            data = _load_json(cat_path)
            self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
            self.assertIs(schema["additionalProperties"], False)
            self.assertEqual(validate_payload(data, schema), [], str(cat_path))
            self.assertTrue(validate_payload({**data, "unexpected": True}, schema))

        # Verify cloud_nvidia_nim_default updated cleanly with zero embedded onboarding metadata.
        models = _load_json("catalogs/models.json")["models"]
        by_id = {item["model_id"]: item for item in models}
        nim = by_id["cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b"]
        self.assertTrue(str(nim.get("upstream_model") or "").strip())
        self.assertIs(nim["supports_vision"], True)
        self.assertEqual(nim["secret_ref"], "secret://local_env/workspace/nvidia_nim_api_key")
        for item in models:
            self.assertNotIn("capability_labels", item, item["model_id"])
            self.assertNotIn("onboarding_profile", item, item["model_id"])

        # Verify catalogs/secrets.json omits embedded onboarding_guidance.
        secrets = _load_json("catalogs/secrets.json")["adapters"]
        for adapter in secrets:
            self.assertNotIn("onboarding_guidance", adapter, adapter["id"])

        # Verify onboarding_presets.json payload templates stay free of disallowed inline fields.
        presets = _load_json("catalogs/onboarding_presets.json")["presets"]
        for preset in presets:
            tpl = preset["payload_template"]
            self.assertNotIn("onboarding_profile", tpl, preset["preset_id"])
            self.assertNotIn("capability_labels", tpl, preset["preset_id"])

    def test_backward_compatible_adapter_and_harness_lookups_use_centralized_catalogs(
        self,
    ) -> None:
        """Existing adapter and harness helpers resolve capability labels and setup steps."""
        models_catalog = _load_json("catalogs/models.json")
        secrets_catalog = _load_json("catalogs/secrets.json")

        cap_map = load_model_capabilities_map()
        prof_map = load_onboarding_profiles_map()
        self.assertIn("cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b", cap_map)
        self.assertIn(("models.json", "cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b"), prof_map)
        self.assertIn(("secrets.json", "bitwarden"), prof_map)
        expected_nim_model = next(
            m["upstream_model"]
            for m in models_catalog["models"]
            if m["model_id"] == "cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b"
        )
        self.assertEqual(
            prof_map[("models.json", "cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b")][
                "default_upstream_model"
            ],
            expected_nim_model,
        )

        # Model slot helpers work seamlessly with normalized catalogs.
        nim_resolved = resolve_model_slot_profile(
            models_catalog, "cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b"
        )
        self.assertEqual(nim_resolved["upstream_model"], expected_nim_model)
        self.assertEqual(nim_resolved["capability_labels"]["provider_family"], "nvidia_nim")

        expected_local_model = prof_map[("models.json", "local_ollama_qwen3_8_27b")][
            "default_upstream_model"
        ]
        self.assertTrue(expected_local_model)
        with patch.dict(
            "os.environ", {"MPROVENAI_LOCAL_MODEL": "", "MPROVENAI_LOCAL_ENDPOINT": ""}
        ):
            ollama_resolved = resolve_model_slot_profile(models_catalog, "local_ollama_qwen3_8_27b")
        self.assertEqual(ollama_resolved["upstream_model"], expected_local_model)
        self.assertEqual(ollama_resolved["capability_labels"]["runtime_class"], "local_ollama")

        vision_candidates = list_model_slots_by_capability(
            models_catalog, provider_family="nvidia_nim"
        )
        vision_by_id = {item["model_id"]: item for item in vision_candidates}
        self.assertTrue(
            {
                "cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b",
                "cloud_nvidia_nim_minimax_m3_1_flash",
                "cloud_nvidia_nim_nemotron_3_5_lightning_30b_a3b",
            }.issubset(vision_by_id)
        )
        self.assertEqual(
            vision_by_id["cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b"][
                "default_upstream_model"
            ],
            prof_map[("models.json", "cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b")][
                "default_upstream_model"
            ],
        )

        # Secret backend helpers resolve setup_steps and templates from onboarding_profiles.json.
        secret_options = list_secret_backend_options(secrets_catalog)
        by_adapter = {opt["adapter_id"]: opt for opt in secret_options}
        self.assertTrue(by_adapter["bitwarden"]["setup_steps"])
        self.assertEqual(
            by_adapter["bitwarden"]["ref_template"],
            "secret://bitwarden/<scope>/<key_name>",
        )
        self.assertEqual(by_adapter["os_keyring"]["storage_boundary"], "os_keychain")

        synthetic_val = "".join(["nvapi-", "Z" * 24])
        resolver = EnvSecretResolver(
            env_getter={"MPROVENAI_SECRET_WORKSPACE_NVIDIA_NIM_API_KEY": synthetic_val}.get
        )
        sec_check = validate_secret_ref_setup(
            "secret://local_env/workspace/nvidia_nim_api_key",
            secrets_catalog=secrets_catalog,
            secret_resolver=resolver,
            probe_resolve=True,
        )
        self.assertTrue(sec_check.ready, sec_check.errors)
        self.assertTrue(sec_check.setup_steps)

        guided = verify_guided_secret_onboarding(
            adapter_id="local_env",
            scope="workspace",
            key_name="nvidia_nim_api_key",
            secrets_catalog=secrets_catalog,
            secret_resolver=resolver,
            probe_resolve=True,
        )
        self.assertTrue(guided["ready"], guided["errors"])
        self.assertTrue(guided["setup_steps"])
        self.assertNotIn(synthetic_val, repr(guided))

        # Staged candidate drafting keeps entry_payload normalized and emits companion records.
        drafted = draft_planned_candidate_batch(
            [
                {
                    "preset_id": "cloud_routed_model",
                    "user_inputs": {
                        "model_id": "cloud_nim_multimodal_candidate",
                        "endpoint_url": "https://integrate.api.nvidia.com/v1",
                        "upstream_model": "nvidia/nemotron-3.5-super-vl-120b-a12b",
                        "secret_adapter_id": "bitwarden",
                        "secret_scope": "workspace",
                        "secret_key_name": "nvidia_nim_api_key",
                        "capability_labels": {
                            "runtime_class": "cloud_openai_compatible",
                            "provider_family": "nvidia_nim",
                            "workflow_roles": ["drafter", "mismatch_checker"],
                            "strengths": ["multimodal_vision", "structured_json"],
                            "speed_tier": "balanced",
                            "cost_profile": "free_tier_or_low_cost",
                        },
                        "onboarding_profile": {
                            "deployment_mode": "cloud_direct",
                            "requires_api_key": True,
                            "endpoint_template": "https://integrate.api.nvidia.com/v1",
                            "default_upstream_model": "nvidia/nemotron-3.5-super-vl-120b-a12b",
                            "local_runtime_hint": None,
                        },
                        "description": "Staged NVIDIA NIM multimodal candidate slot.",
                    },
                }
            ]
        )
        self.assertEqual(drafted["status"], "validated", drafted["errors"])
        first_item = drafted["results"][0]
        self.assertNotIn("capability_labels", first_item["record"]["entry_payload"])
        self.assertNotIn("onboarding_profile", first_item["record"]["entry_payload"])
        companion_targets = {c["target_catalog"] for c in first_item["companion_records"]}
        self.assertEqual(companion_targets, {"model_capabilities.json", "onboarding_profiles.json"})

    def test_catalog_normalization_gate_blocks_violations_deterministically(self) -> None:
        """catalog_normalization_gate catches inline bloat, orphans, and bad preset templates."""
        self.assertEqual(validate_catalog_normalization(Path(".")), [])

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            _copy_catalogs_tree(root)

            # 1. Injecting inline onboarding_profile into models.json and onboarding_guidance
            # into secrets.json blocks deterministically.
            models_path = iter_catalog_source_files(root / "catalogs" / "models.json")[0]
            models_data = _load_json(models_path)
            models_data["models"][0]["onboarding_profile"] = {
                "deployment_mode": "local_endpoint",
                "requires_api_key": False,
            }
            models_data["models"][0]["capability_labels"] = {"provider_family": "ollama"}
            models_path.write_text(json.dumps(models_data), encoding="utf-8")

            secrets_path = root / "catalogs" / "secrets.json"
            secrets_data = _load_json(secrets_path)
            secrets_data["adapters"][0]["onboarding_guidance"] = {"setup_steps": ["step"]}
            secrets_path.write_text(json.dumps(secrets_data), encoding="utf-8")

            # 2. Injecting an orphan model_capabilities entry and removing coverage blocks.
            caps_path = iter_catalog_source_files(root / "catalogs" / "model_capabilities.json")[0]
            caps_data = _load_json(caps_path)
            caps_data["model_capabilities"][0]["model_id"] = "nonexistent_model_slot"
            caps_path.write_text(json.dumps(caps_data), encoding="utf-8")

            # 3. Injecting an orphan onboarding profile and wrong secret prefix blocks.
            prof_files = iter_catalog_source_files(root / "catalogs" / "onboarding_profiles.json")
            secret_prof_path = next(
                p for p in prof_files if "secrets:bitwarden" in p.read_text(encoding="utf-8")
            )
            profs_data = _load_json(secret_prof_path)
            profs_data["profiles"].append(
                {
                    "profile_id": "models:ghost_slot",
                    "entity_catalog": "models.json",
                    "entity_id": "ghost_slot",
                    "entity_kind": "model",
                    "schema_maturity": "provisional",
                    "status": "active",
                }
            )
            for item in profs_data["profiles"]:
                if item["profile_id"] == "secrets:bitwarden":
                    item["ref_template"] = "secret://wrong_adapter/<scope>/<key>"
            secret_prof_path.write_text(json.dumps(profs_data), encoding="utf-8")

            # 4. Injecting inline onboarding_profile into onboarding_presets.json template blocks.
            presets_path = root / "catalogs" / "onboarding_presets.json"
            presets_data = _load_json(presets_path)
            presets_data["presets"][0]["payload_template"]["onboarding_profile"] = {}
            presets_path.write_text(json.dumps(presets_data), encoding="utf-8")

            errors = validate_catalog_normalization(root)
            joined = " | ".join(errors)
            self.assertIn("models.json", joined)
            self.assertIn("capability_labels", joined)
            self.assertIn("onboarding_profile", joined)
            self.assertIn("secrets.json", joined)
            self.assertIn("onboarding_guidance", joined)
            self.assertIn("orphan model_id 'nonexistent_model_slot'", joined)
            self.assertIn(
                "missing companion record for models.json entry 'local_ollama_qwen3_8_27b'", joined
            )
            self.assertIn("orphan entity_id 'ghost_slot'", joined)
            self.assertIn("ref_template requires prefix 'secret://bitwarden/'", joined)
            self.assertIn("onboarding_presets.json (local_ollama_model)", joined)

    def test_companion_entry_onboarding_validates_foreign_keys_and_rejects_orphans(self) -> None:
        """validate_catalog_entry_onboarding checks foreign keys for companion catalogs."""
        bad_cap = validate_catalog_entry_onboarding(
            {
                "target_catalog": "model_capabilities.json",
                "entry_id": "missing_slot",
                "target_status": "planned",
                "entry_payload": {
                    "model_id": "missing_slot",
                    "runtime_class": "local_ollama",
                    "provider_family": "ollama",
                    "workflow_roles": ["drafter"],
                    "strengths": ["private_local"],
                    "speed_tier": "fast",
                    "cost_profile": "zero_local",
                    "schema_maturity": "provisional",
                },
                "provenance": {"submitted_by": "developer", "source": "manual_pr"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            }
        )
        self.assertEqual(bad_cap["status"], "blocked")
        self.assertTrue(any("absent from models.json" in err for err in bad_cap["errors"]))

        bad_prof = validate_catalog_entry_onboarding(
            {
                "target_catalog": "onboarding_profiles.json",
                "entry_id": "secrets:ghost_vault",
                "target_status": "active",
                "entry_payload": {
                    "profile_id": "secrets:ghost_vault",
                    "entity_catalog": "secrets.json",
                    "entity_id": "ghost_vault",
                    "entity_kind": "secret_adapter",
                    "ref_template": "secret://wrong/<scope>/<key>",
                    "storage_boundary": "external_vault",
                    "setup_steps": ["Store credentials strictly outside Git."],
                    "supports_guided_setup": True,
                    "schema_maturity": "provisional",
                    "status": "active",
                },
                "provenance": {"submitted_by": "developer", "source": "manual_pr"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            }
        )
        self.assertEqual(bad_prof["status"], "blocked")
        joined = " | ".join(bad_prof["errors"])
        self.assertIn("absent from secrets.json", joined)
        self.assertIn("ref_template requires prefix", joined)

    def test_boundaries_complexity_security_and_all_active_gates_pass(self) -> None:
        """Projection purity, adapter isolation, complexity <= 10, security, and gates pass."""
        scoped_py = [
            Path("src/mprovenAI/harness/catalog_hygiene.py"),
            *sorted(Path("src/mprovenAI/harness/catalog_hygiene_checks").glob("*.py")),
        ]
        self.assertEqual(module_boundary_check(Path(".")), [])
        self.assertEqual(complexity_cap_check(scoped_py, max_complexity=10), [])
        self.assertEqual(static_security_scan(scoped_py), [])
        self.assertFalse(check_catalog_integrity())
        self.assertFalse(
            run_gates_from_catalog(
                only_check_ids=(
                    "catalog_normalization_gate",
                    "catalog_integrity_check",
                    "module_boundary_check",
                )
            )
        )


if __name__ == "__main__":
    unittest.main()
