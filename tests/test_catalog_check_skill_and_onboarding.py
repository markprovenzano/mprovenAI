"""Unit tests for catalog-driven verification check selection and guided onboarding."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from adapters import (
    REDACTED_SECRET_PLACEHOLDER,
    EnvSecretResolver,
    SecretResolverRegistry,
    build_non_technical_onboarding_guide,
    verify_guided_model_onboarding,
    verify_guided_secret_onboarding,
)

from mprovenAI.harness.catalog_hygiene import (
    audit_catalog_hygiene,
    load_catalog_payload,
    validate_catalog_entry_onboarding,
)
from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    module_boundary_check,
    static_security_scan,
)
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.onboarding import (
    ONBOARDING_PRESETS_CATALOG_PATH,
    ONBOARDING_PRESETS_SCHEMA_PATH,
    get_onboarding_preset,
    list_onboarding_presets,
    render_onboarding_record_from_preset,
    validate_guided_onboarding_submission,
    validate_onboarding_presets_catalog,
)
from mprovenAI.harness.run_gates import (
    check_catalog_integrity,
    check_skill_contracts,
    run_gates_from_catalog,
)
from mprovenAI.harness.run_gates import (
    main as run_gates_main,
)
from mprovenAI.harness.skills import (
    SKILLS_CATALOG_PATH,
    core_skill_names,
    load_check_selection_policy,
    matches_scope_pattern,
    resolve_step_skills,
    select_verification_checks,
    validate_check_selection_policy,
)
from mprovenAI.harness.validate import load_schema, validate_payload


class TestCatalogDrivenVerificationCheckSkill(unittest.TestCase):
    """Verify scoped verification check selection, escalation, and token conservation."""

    def test_verification_skill_is_selectively_scoped_preserving_narrow_core_skills(self) -> None:
        """scoped-verification-checks stays non-core and avoids loading on prod or init runs."""
        self.assertEqual(
            core_skill_names(SKILLS_CATALOG_PATH),
            (
                "compact-handoff",
                "one-primary-output",
                "positive-framing",
                "scope-to-projected-slice",
            ),
        )
        self.assertEqual(resolve_step_skills("init", harness_id="prod"), ("init-microstep",))
        self.assertEqual(resolve_step_skills("verify", harness_id="prod"), ())
        self.assertIn("scoped-verification-checks", resolve_step_skills("verify", harness_id="dev"))
        self.assertIn(
            "scoped-verification-checks",
            resolve_step_skills("review", harness_id="ci_review"),
        )
        self.assertIn(
            "scoped-verification-checks",
            resolve_step_skills("onboarding", harness_id="dev"),
        )
        self.assertIn(
            "guided-secret-setup",
            resolve_step_skills("secret_setup", harness_id="prod"),
        )
        self.assertFalse(check_skill_contracts())

    def test_select_verification_checks_conserves_tokens_and_escalates_on_high_impact(self) -> None:
        """Docs and catalog edits select minimal checks while core/schema edits escalate to full."""
        # 1. Docs-only edit on dev harness stays minimal and saves token budget.
        docs_plan = select_verification_checks(["HANDOFF.md", "GLOSSARY.md"], harness_id="dev")
        self.assertEqual(docs_plan["status"], "selected", docs_plan["errors"])
        self.assertEqual(docs_plan["skill_id"], "scoped-verification-checks")
        self.assertEqual(docs_plan["selected_profile_id"], "minimal_scoped")
        self.assertFalse(docs_plan["escalated_to_full"])
        self.assertIn("handoff_check", docs_plan["selected_check_ids"])
        self.assertIn("domain_term_check", docs_plan["selected_check_ids"])
        self.assertIn("secret_scan", docs_plan["selected_check_ids"])
        self.assertGreater(len(docs_plan["skipped_check_ids"]), 10)
        self.assertGreater(docs_plan["estimated_tokens_saved"], 0)

        # 2. Explicit docs_lightweight profile uses even smaller token budget.
        lite_plan = select_verification_checks(
            ["docs/architecture.md"],
            harness_id="dev",
            requested_profile_id="docs_lightweight",
        )
        self.assertEqual(lite_plan["status"], "selected")
        self.assertEqual(lite_plan["selected_profile_id"], "docs_lightweight")
        self.assertEqual(lite_plan["recommended_test_scope"], "none")
        self.assertGreater(lite_plan["estimated_tokens_saved"], docs_plan["estimated_tokens_saved"])

        # 3. Catalog model edit under catalog_targeted selects targeted gates and tests.
        cat_plan = select_verification_checks(
            ["catalogs/models.json"],
            harness_id="crawling_review",
        )
        self.assertEqual(cat_plan["status"], "selected")
        self.assertEqual(cat_plan["selected_profile_id"], "catalog_targeted")
        self.assertIn("model_activation_gate", cat_plan["selected_check_ids"])
        self.assertIn("catalog_integrity_check", cat_plan["selected_check_ids"])
        self.assertIn(
            "test_dynamic_prioritization_and_onboarding.py",
            cat_plan["recommended_test_patterns"],
        )

        # 4. ci_review defaults declaratively to full_verification.
        ci_plan = select_verification_checks(["HANDOFF.md"], harness_id="ci_review")
        self.assertEqual(ci_plan["status"], "selected")
        self.assertEqual(ci_plan["selected_profile_id"], "full_verification")
        self.assertEqual(ci_plan["skipped_check_ids"], [])
        self.assertEqual(ci_plan["recommended_test_scope"], "full_with_coverage")

        # 5. Touching high-impact schema, workflow, or projection file escalates to full.
        for high_impact in (
            "pyproject.toml",
            ".github/workflows/gates.yml",
            "catalogs/schemas/models.json",
            "src/mprovenAI/projection/project.py",
        ):
            esc_plan = select_verification_checks([high_impact], harness_id="dev")
            self.assertEqual(esc_plan["status"], "selected")
            self.assertEqual(esc_plan["selected_profile_id"], "full_verification", high_impact)
            self.assertTrue(esc_plan["escalated_to_full"], high_impact)
            self.assertTrue(any("high_impact_path" in r for r in esc_plan["escalation_reasons"]))

        # 6. Large change set, unclassified file, or force_full escalates safely to full.
        many_files = [f"docs/doc_{idx}.md" for idx in range(12)]
        count_esc = select_verification_checks(many_files, harness_id="dev")
        self.assertTrue(count_esc["escalated_to_full"])
        self.assertTrue(any("change_count_threshold" in r for r in count_esc["escalation_reasons"]))

        unknown_file_esc = select_verification_checks(["scripts/custom.sh"], harness_id="dev")
        self.assertTrue(unknown_file_esc["escalated_to_full"])
        self.assertTrue(
            any("unclassified_path" in r for r in unknown_file_esc["escalation_reasons"])
        )

        forced_plan = select_verification_checks(["HANDOFF.md"], harness_id="dev", force_full=True)
        self.assertTrue(forced_plan["escalated_to_full"])
        self.assertIn("explicit_force_full", forced_plan["escalation_reasons"])

    def test_check_selection_policy_validation_and_scoped_gate_runner_fail_closed(self) -> None:
        """Invalid policy refs block cleanly; scoped run_gates executes minimal checks."""
        policy, skill_id, load_errs = load_check_selection_policy()
        self.assertEqual(load_errs, [])
        self.assertEqual(skill_id, "scoped-verification-checks")
        assert policy is not None

        bad_policy = json.loads(json.dumps(policy))
        bad_policy["default_profile_id"] = "nonexistent_default"
        bad_policy["harness_default_profiles"]["dev"] = "missing_harness_profile"
        bad_policy["profiles"][0]["include_always_check_ids"] = ["unknown_gate_xyz"]
        bad_policy["profiles"][0]["scope_rules"][0]["escalate_to_profile"] = "ghost_profile"
        errs = validate_check_selection_policy(bad_policy, known_gate_ids={"secret_scan"})
        joined = " | ".join(errs)
        self.assertIn("nonexistent_default", joined)
        self.assertIn("missing_harness_profile", joined)
        self.assertIn("unknown_gate_xyz", joined)
        self.assertIn("ghost_profile", joined)

        # Unknown profile or disallowed harness fails closed.
        blocked_prof = select_verification_checks(
            ["HANDOFF.md"],
            harness_id="dev",
            requested_profile_id="ghost_profile",
        )
        self.assertEqual(blocked_prof["status"], "blocked")
        blocked_harness = select_verification_checks(
            ["HANDOFF.md"],
            harness_id="prod",
            requested_profile_id="minimal_scoped",
        )
        self.assertEqual(blocked_harness["status"], "blocked")

        # Pattern matcher supports Windows separators and recursive globs.
        self.assertTrue(matches_scope_pattern(r"src\mprovenAI\harness\skills.py", "src/**/*.py"))
        self.assertTrue(matches_scope_pattern("HANDOFF.md", "HANDOFF.md"))
        self.assertFalse(matches_scope_pattern("", "*.py"))

        # Scoped run_gates_from_catalog and CLI plan-only execute cleanly.
        self.assertEqual(
            run_gates_from_catalog(
                changed_files=["HANDOFF.md"],
                harness_id="dev",
                verification_profile_id="docs_lightweight",
            ),
            0,
        )
        self.assertEqual(
            run_gates_main(["--changed-files", "HANDOFF.md", "--harness", "dev", "--plan-only"]),
            0,
        )
        self.assertEqual(
            run_gates_from_catalog(
                changed_files=["HANDOFF.md"],
                harness_id="dev",
                verification_profile_id="ghost_profile",
            ),
            1,
        )


class TestGuidedOnboardingPresetsAndSecretSafety(unittest.TestCase):
    """Verify onboarding presets catalog, guided rendering, redaction, and edge adapters."""

    def test_onboarding_presets_catalog_validates_strictly_with_non_sensitive_forms(self) -> None:
        """catalogs/onboarding_presets.json validates strictly with positive framing and hygiene."""
        schema_text = ONBOARDING_PRESETS_SCHEMA_PATH.read_text(encoding="utf-8")
        catalog_text = ONBOARDING_PRESETS_CATALOG_PATH.read_text(encoding="utf-8")
        for text in (schema_text, catalog_text):
            self.assertEqual(negative_framing_detector(text), [])
            self.assertEqual(stateful_drift_detector(text), [])

        schema = load_schema(ONBOARDING_PRESETS_SCHEMA_PATH)
        data = json.loads(catalog_text)
        self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
        self.assertIs(schema["additionalProperties"], False)
        self.assertEqual(validate_payload(data, schema), [])
        self.assertEqual(validate_onboarding_presets_catalog(Path(".")), [])

        model_presets = list_onboarding_presets(entry_kind="model")
        self.assertGreaterEqual(len(model_presets), 3)
        small_model_presets = list_onboarding_presets(audience="small_local_model")
        self.assertGreaterEqual(len(small_model_presets), 4)
        self.assertIsNone(get_onboarding_preset("nonexistent_preset"))

    def test_guided_onboarding_renders_and_validates_models_skills_tools_and_secrets(self) -> None:
        """All preset kinds render and pass deterministic onboarding and check-plan selection."""
        # 1. Local Ollama model slot (zero API keys, safe planned default).
        local_res = validate_guided_onboarding_submission(
            "local_ollama_model",
            {
                "model_id": "local_ollama_demo_slot",
                "upstream_model": "qwen2.5:7b",
                "description": "Private workstation Ollama slot for fast local microsteps.",
            },
            submitted_by="non_technical_user",
        )
        self.assertEqual(local_res["status"], "validated", local_res["errors"])
        self.assertEqual(local_res["record"]["target_status"], "planned")
        self.assertEqual(local_res["record"]["entry_payload"]["secret_ref"], None)
        self.assertEqual(
            local_res["verification_plan"]["selected_profile_id"],
            "catalog_targeted",
        )

        # 2. Cloud routed model slot (external secret:// reference only).
        cloud_res = validate_guided_onboarding_submission(
            "cloud_routed_model",
            {
                "model_id": "cloud_guided_demo_slot",
                "endpoint_url": "https://gateway.example.internal/v1",
                "secret_adapter_id": "local_env",
                "secret_scope": "workspace",
                "secret_key_name": "guided_demo_key",
                "description": "Cloud reasoning slot backed by an external secret store.",
            },
        )
        self.assertEqual(cloud_res["status"], "validated", cloud_res["errors"])
        self.assertEqual(
            cloud_res["record"]["entry_payload"]["secret_ref"],
            "secret://local_env/workspace/guided_demo_key",
        )
        self.assertTrue(cloud_res["setup_steps"])

        # 3. Scoped inline skill (comma-separated steps accepted cleanly).
        skill_res = validate_guided_onboarding_submission(
            "scoped_inline_skill",
            {
                "skill_id": "guided-changelog-check",
                "description": "Verify changelog notes stay concise and affirmative.",
                "purpose": "Confirm changelog entries summarize merged updates accurately.",
                "exit_condition": "Changelog summary validates cleanly against step_decision.",
                "steps": "docs, review",
            },
            submitted_by="small_local_model",
        )
        self.assertEqual(skill_res["status"], "validated", skill_res["errors"])
        self.assertEqual(skill_res["record"]["entry_payload"]["steps"], ["docs", "review"])
        self.assertFalse(skill_res["record"]["entry_payload"]["is_core"])

        # 4. Reusable MCP tool with mcp_server override.
        tool_res = validate_guided_onboarding_submission(
            "reusable_cli_or_mcp_tool",
            {
                "tool_id": "guided-docs-mcp",
                "category": "docs_validation",
                "adapter_type": "mcp_server",
                "mcp_server": "docs_validator_mcp",
                "install_hint": "Configure docs_validator_mcp in user configuration.",
                "description": "Read-only MCP tool validating documentation structure.",
            },
        )
        self.assertEqual(tool_res["status"], "validated", tool_res["errors"])
        self.assertEqual(tool_res["record"]["entry_payload"]["mcp_server"], "docs_validator_mcp")

        # 5. Guided secret:// reference setup.
        sec_res = validate_guided_onboarding_submission(
            "guided_secret_reference",
            {
                "secret_adapter_id": "os_keyring",
                "secret_scope": "personal",
                "secret_key_name": "provider_token",
            },
        )
        self.assertEqual(sec_res["status"], "validated", sec_res["errors"])
        self.assertEqual(sec_res["secret_ref"], "secret://os_keyring/personal/provider_token")
        self.assertTrue(sec_res["setup_steps"])

    def test_guided_onboarding_blocks_and_redacts_raw_secrets_pii_and_bad_inputs(self) -> None:
        """Raw API keys or PII in any onboarding input block with full redaction."""
        synthetic_key = "".join(["sk-proj-", "K" * 24])
        synthetic_email = "person.sample" + "@" + "example.org"

        raw_key_res = validate_guided_onboarding_submission(
            "cloud_routed_model",
            {
                "model_id": "cloud_leak_attempt",
                "endpoint_url": "https://gateway.example.internal/v1",
                "secret_adapter_id": "local_env",
                "secret_scope": "workspace",
                "secret_key_name": synthetic_key,
                "description": "Attempt pasting raw API key into key label.",
            },
        )
        self.assertEqual(raw_key_res["status"], "blocked")
        self.assertIn(REDACTED_SECRET_PLACEHOLDER, " ".join(raw_key_res["errors"]))
        self.assertNotIn(synthetic_key, repr(raw_key_res))

        pii_res = render_onboarding_record_from_preset(
            "local_ollama_model",
            {
                "model_id": "local_pii_attempt",
                "upstream_model": "llama3.1:8b",
                "description": f"Owned by {synthetic_email}",
            },
        )
        self.assertEqual(pii_res["status"], "blocked")
        self.assertNotIn(synthetic_email, repr(pii_res))

        # Missing required fields and unknown secret adapters emit plain-English errors.
        missing_res = render_onboarding_record_from_preset("local_ollama_model", {})
        self.assertEqual(missing_res["status"], "blocked")
        self.assertTrue(any("model_id" in err for err in missing_res["errors"]))

        bad_adapter_res = render_onboarding_record_from_preset(
            "guided_secret_reference",
            {
                "secret_adapter_id": "unknown_vault",
                "secret_scope": "workspace",
                "secret_key_name": "my_key",
            },
        )
        self.assertEqual(bad_adapter_res["status"], "blocked")
        self.assertTrue(any("unknown_vault" in err for err in bad_adapter_res["errors"]))

        # Negative framing in user description is caught by deterministic onboarding validation.
        neg_res = validate_guided_onboarding_submission(
            "local_ollama_model",
            {
                "model_id": "local_negative_framing_slot",
                "upstream_model": "llama3.1:8b",
                "description": "Do not use this slot for production tasks.",
            },
        )
        self.assertEqual(neg_res["status"], "blocked")
        self.assertTrue(any("negative framing" in err for err in neg_res["errors"]))

    def test_adapter_guided_onboarding_helpers_and_preset_hygiene_ratchet(self) -> None:
        """Isolated adapters/onboarding.py helpers and preset hygiene checks pass and fail safe."""
        models_catalog, _err = load_catalog_payload(Path("catalogs/models.json"))
        assert models_catalog is not None
        secrets_catalog = json.loads(Path("catalogs/secrets.json").read_text(encoding="utf-8"))
        cloud_preset = get_onboarding_preset("cloud_routed_model")
        assert cloud_preset is not None

        guide = build_non_technical_onboarding_guide(cloud_preset, secrets_catalog=secrets_catalog)
        self.assertEqual(guide["preset_id"], "cloud_routed_model")
        self.assertTrue(guide["questions"])
        self.assertGreaterEqual(len(guide["secret_store_options"]), 5)

        synthetic_secret = "".join(["sk-proj-", "M" * 24])
        fake_env = {"MPROVENAI_SECRET_WORKSPACE_DEMO_KEY": synthetic_secret}
        resolver = EnvSecretResolver(env_getter=fake_env.get)
        registry = SecretResolverRegistry([resolver], secrets_catalog=secrets_catalog)

        sec_ok = verify_guided_secret_onboarding(
            adapter_id="local_env",
            scope="workspace",
            key_name="demo_key",
            secrets_catalog=secrets_catalog,
            secret_resolver=resolver,
            environment="local",
            probe_resolve=True,
        )
        self.assertTrue(sec_ok["ready"], sec_ok["errors"])
        self.assertTrue(sec_ok["resolved"])
        self.assertEqual(sec_ok["expected_env_var"], "MPROVENAI_SECRET_WORKSPACE_DEMO_KEY")
        self.assertNotIn(synthetic_secret, repr(sec_ok))

        sec_bad = verify_guided_secret_onboarding(
            adapter_id="unknown_store",
            scope="workspace",
            key_name=synthetic_secret,
            secrets_catalog=secrets_catalog,
        )
        self.assertFalse(sec_bad["ready"])
        self.assertEqual(sec_bad["secret_ref"], REDACTED_SECRET_PLACEHOLDER)
        self.assertNotIn(synthetic_secret, repr(sec_bad))

        rendered = validate_guided_onboarding_submission(
            "cloud_routed_model",
            {
                "model_id": "cloud_adapter_probe_slot",
                "endpoint_url": "https://gateway.example.internal/v1",
                "secret_adapter_id": "local_env",
                "secret_scope": "workspace",
                "secret_key_name": "demo_key",
                "description": "Guided cloud slot verified at adapter edge.",
            },
        )
        self.assertEqual(rendered["status"], "validated")
        edge_report = verify_guided_model_onboarding(
            rendered["record"]["entry_payload"],
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            secret_resolver=registry,
            environment="local",
            probe_secret=True,
        )
        self.assertTrue(edge_report["ready"], edge_report["issues"])
        self.assertTrue(edge_report["secret_resolved"])
        self.assertNotIn(synthetic_secret, repr(edge_report))

        # Candidate preset with unknown verification_profile_id blocks via onboarding gate.
        bad_preset: dict[str, Any] = json.loads(json.dumps(cloud_preset))
        bad_preset["preset_id"] = "bad_profile_preset"
        bad_preset["verification_profile_id"] = "nonexistent_profile"
        bad_preset_res = validate_catalog_entry_onboarding(
            {
                "target_catalog": "onboarding_presets.json",
                "entry_id": "bad_profile_preset",
                "target_status": "active",
                "entry_payload": bad_preset,
                "provenance": {"submitted_by": "developer", "source": "manual_pr"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            }
        )
        self.assertEqual(bad_preset_res["status"], "blocked")
        self.assertTrue(any("nonexistent_profile" in err for err in bad_preset_res["errors"]))

        # Verify hygiene, architectural boundaries, complexity cap, security scan, and gates.
        hygiene = audit_catalog_hygiene(Path("."))
        self.assertEqual(hygiene["errors"], [])
        self.assertIn("onboarding_presets.json", hygiene["protected_catalogs"])
        self.assertEqual(module_boundary_check(Path(".")), [])
        scoped_py = [
            Path("src/mprovenAI/harness/onboarding.py"),
            Path("src/mprovenAI/harness/skills.py"),
            *sorted(Path("src/mprovenAI/harness/onboarding_engine").glob("*.py")),
            *sorted(Path("src/mprovenAI/harness/skill_engine").glob("*.py")),
        ]
        self.assertEqual(complexity_cap_check(scoped_py, max_complexity=10), [])
        self.assertEqual(static_security_scan(scoped_py), [])
        self.assertFalse(check_catalog_integrity())
        self.assertFalse(
            run_gates_from_catalog(
                only_check_ids=(
                    "skill_contracts_check",
                    "catalog_onboarding_and_retention_gate",
                    "catalog_integrity_check",
                )
            )
        )

        # Isolated missing-catalog check fails closed cleanly.
        with tempfile.TemporaryDirectory() as tmp_dir:
            self.assertTrue(
                validate_onboarding_presets_catalog(
                    Path(tmp_dir), presets_path=Path(tmp_dir) / "absent.json"
                )
            )


if __name__ == "__main__":
    unittest.main()
