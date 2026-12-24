"""Unit tests for starter roles, starter scoped skills, schema columns, resilience, and roadmap."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import iter_catalog_source_files, load_catalog_payload
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.runtime_policy import select_next_roadmap_slice
from mprovenAI.harness.skills import SKILLS_CATALOG_PATH, core_skill_names
from mprovenAI.harness.validate import load_schema, validate_payload

STARTER_ROLE_IDS: tuple[str, ...] = (
    "strategic_advisor",
    "orchestrator_router",
    "implementation_planner",
    "scoped_code_worker",
    "structured_critic_checker",
)

STARTER_SKILL_IDS: tuple[str, ...] = (
    "session-kickoff-brief",
    "builder-prompt-synthesis",
    "structured-diff-review",
    "task-decomposition-plan",
    "strict-json-self-repair",
)
ACTIVATED_SKILL_IDS: frozenset[str] = frozenset(
    {"structured-diff-review", "strict-json-self-repair"}
)
ACTIVATED_ROLE_IDS: frozenset[str] = frozenset({"scoped_code_worker", "structured_critic_checker"})

EXPECTED_CORE_SKILLS: tuple[str, ...] = (
    "compact-handoff",
    "one-primary-output",
    "positive-framing",
    "scope-to-projected-slice",
)


def _load_catalog(rel_path: str) -> dict[str, Any]:
    """Load a single-file or domain-sharded catalog under ``catalogs/``."""
    payload, err = load_catalog_payload(Path(rel_path))
    if err is not None or payload is None:
        raise AssertionError(f"failed loading {rel_path}: {err}")
    return payload


class TestStarterRolesAndSkillsCatalog(unittest.TestCase):
    """Verify future-proof schemas, staged starter roles/skills, resilience, and roadmap sync."""

    def test_roles_and_skills_schemas_accept_provisional_fields_and_reject_extras(self) -> None:
        """Optional provisional columns validate cleanly while additionalProperties stay closed."""
        roles_schema = load_schema(Path("catalogs/schemas/roles.json"))
        skills_schema = load_schema(Path("catalogs/schemas/skills.json"))
        self.assertEqual(roles_schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
        self.assertEqual(skills_schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
        self.assertIs(roles_schema["additionalProperties"], False)
        self.assertIs(roles_schema["properties"]["roles"]["items"]["additionalProperties"], False)
        self.assertIs(skills_schema["additionalProperties"], False)
        self.assertIs(skills_schema["properties"]["skills"]["items"]["additionalProperties"], False)

        valid_role: dict[str, Any] = {
            "role_id": "synthetic_planner",
            "role_name": "Synthetic Planner",
            "description": "Drafts compact single-slice plans for verification.",
            "perspective": "Methodical planner validating schema contracts.",
            "assigned_checks": ["catalog_integrity_check"],
            "tone_profile": "affirmative_concise",
            "verbosity_level": "compact",
            "thinking_protocol": "single_primary_output",
            "bias_mitigations": ["verify_against_catalogs"],
            "delegation_tier": "complex_reasoning",
            "default_input_format_id": "minimal_ledger_slice",
            "default_output_format_id": "step_decision_card",
            "default_skills": ["task-decomposition-plan"],
            "allowed_tool_categories": ["repository_read", "schema_validation"],
            "schema_maturity": "provisional",
            "status": "planned",
        }
        self.assertEqual(validate_payload({"roles": [valid_role]}, roles_schema), [])
        self.assertTrue(
            validate_payload({"roles": [{**valid_role, "unknown_col": "nope"}]}, roles_schema)
        )
        self.assertTrue(
            validate_payload(
                {"roles": [{**valid_role, "delegation_tier": "invalid_tier"}]}, roles_schema
            )
        )

        valid_skill: dict[str, Any] = {
            "skill_id": "synthetic-repair",
            "description": "Repairs a candidate JSON payload on retry.",
            "file_path": None,
            "is_core": False,
            "domain_tags": ["planning", "json_repair", "git"],
            "schema_maturity": "provisional",
            "status": "planned",
        }
        self.assertEqual(validate_payload({"skills": [valid_skill]}, skills_schema), [])
        self.assertTrue(
            validate_payload({"skills": [{**valid_skill, "extra_field": 1}]}, skills_schema)
        )
        self.assertEqual(
            skills_schema["properties"]["skills"]["items"]["properties"]["domain_tags"]["items"][
                "pattern"
            ],
            "^[a-z][a-z0-9_-]*$",
        )
        self.assertTrue(
            validate_payload({"skills": [{**valid_skill, "domain_tags": [""]}]}, skills_schema)
        )
        self.assertTrue(
            validate_payload({"skills": [{**valid_skill, "domain_tags": [123]}]}, skills_schema)
        )

    def test_starter_roles_load_stay_planned_and_reference_valid_catalog_ids(self) -> None:
        """Starter roles load, join valid formats and skills, and keep affirmative framing."""
        roles_data = _load_catalog("catalogs/roles.json")
        input_formats = {
            item["format_id"]
            for item in _load_catalog("catalogs/input_formats.json")["input_formats"]
        }
        output_formats = {
            item["format_id"]
            for item in _load_catalog("catalogs/output_formats.json")["output_formats"]
        }
        skill_ids = {item["skill_id"] for item in _load_catalog("catalogs/skills.json")["skills"]}
        roles_by_id = {entry["role_id"]: entry for entry in roles_data["roles"]}

        self.assertEqual(
            validate_payload(roles_data, load_schema(Path("catalogs/schemas/roles.json"))), []
        )
        for role_id in STARTER_ROLE_IDS:
            self.assertIn(role_id, roles_by_id)
            role = roles_by_id[role_id]
            expected_status = "active" if role_id in ACTIVATED_ROLE_IDS else "planned"
            self.assertEqual(role["status"], expected_status)
            self.assertEqual(role["schema_maturity"], "provisional")
            self.assertIn(
                role["delegation_tier"],
                {"routine_local", "standard_balanced", "complex_reasoning", "extended_synthesis"},
            )
            self.assertIn(role["default_input_format_id"], input_formats)
            self.assertIn(role["default_output_format_id"], output_formats)
            self.assertTrue(role["default_skills"])
            for sid in role["default_skills"]:
                self.assertIn(sid, skill_ids, f"{role_id} references unknown skill {sid}")
            self.assertTrue(role["allowed_tool_categories"])
            serialized = json.dumps(role, sort_keys=True)
            self.assertEqual(negative_framing_detector(serialized), [], role_id)
            self.assertEqual(stateful_drift_detector(serialized), [], role_id)

    def test_starter_skills_load_stay_planned_non_core_and_preserve_four_core_skills(self) -> None:
        """Wave 1 skills are active in the scoped shard; remaining starters stay planned."""
        skills_data = _load_catalog("catalogs/skills.json")
        self.assertEqual(
            validate_payload(skills_data, load_schema(Path("catalogs/schemas/skills.json"))), []
        )
        self.assertEqual(core_skill_names(SKILLS_CATALOG_PATH), EXPECTED_CORE_SKILLS)

        core_shard = json.loads(Path("catalogs/skills/01_core_skills.json").read_text("utf-8"))
        self.assertEqual(
            tuple(entry["skill_id"] for entry in core_shard["skills"]), EXPECTED_CORE_SKILLS
        )
        self.assertTrue(all(entry["is_core"] is True for entry in core_shard["skills"]))

        shard_names = [path.name for path in iter_catalog_source_files(SKILLS_CATALOG_PATH)]
        self.assertIn("99_planned_candidates.json", shard_names)
        planned_shard = json.loads(
            Path("catalogs/skills/99_planned_candidates.json").read_text("utf-8")
        )
        planned_by_id = {entry["skill_id"]: entry for entry in planned_shard["skills"]}
        all_by_id = {entry["skill_id"]: entry for entry in skills_data["skills"]}

        scoped_ids = {
            entry["skill_id"]
            for entry in json.loads(
                Path("catalogs/skills/02_scoped_skills.json").read_text("utf-8")
            )["skills"]
        }
        for skill_id in STARTER_SKILL_IDS:
            self.assertIn(skill_id, all_by_id)
            entry = all_by_id[skill_id]
            if skill_id in ACTIVATED_SKILL_IDS:
                self.assertIn(skill_id, scoped_ids)
                self.assertNotIn(skill_id, planned_by_id)
                self.assertEqual(entry["status"], "active")
            else:
                self.assertIn(skill_id, planned_by_id)
                self.assertEqual(entry["status"], "planned")
            self.assertIs(entry["is_core"], False)
            self.assertIsNone(entry["file_path"])
            self.assertEqual(entry["schema_maturity"], "provisional")
            self.assertTrue(entry["applies_to_harnesses"])
            self.assertTrue(entry["steps"])
            self.assertTrue(entry["domain_tags"])
            serialized = json.dumps(entry, sort_keys=True)
            self.assertEqual(negative_framing_detector(serialized), [], skill_id)
            self.assertEqual(stateful_drift_detector(serialized), [], skill_id)

    def test_schema_validation_retry_is_active_with_bounded_retry_config(self) -> None:
        """schema_validation_retry is active in catalogs/resilience.json with bounded retries."""
        resilience = _load_catalog("catalogs/resilience.json")
        by_id = {entry["policy_id"]: entry for entry in resilience["resilience"]}
        policy = by_id["schema_validation_retry"]
        self.assertEqual(policy["status"], "active")
        self.assertEqual(policy["max_retries"], 2)
        self.assertEqual(policy["retry_input_format_id"], "expanded_retry_slice")
        self.assertIs(policy["inject_error_trace"], True)

    def test_roadmap_archived_pr_106_updated_thin_ui_and_added_role_contracts_slice(self) -> None:
        """PR #106 is archived, thin UI includes headless Ollama recovery, and next slice exists."""
        roadmap = _load_catalog("catalogs/roadmap.json")
        completed = _load_catalog("catalogs/roadmap_completed.json")
        active_by_id = {entry["slice_id"]: entry for entry in roadmap["slices"]}
        completed_by_id = {entry["slice_id"]: entry for entry in completed["completed_slices"]}

        self.assertNotIn("modular-catalog-ingestion-pipeline", active_by_id)
        archived_106 = completed_by_id["modular-catalog-ingestion-pipeline"]
        self.assertEqual(archived_106["status"], "completed")
        self.assertEqual(archived_106["pr_ref"], "#106")
        self.assertEqual(archived_106["merged_commit"], "1d75a888515b6362f24ac32283a10dd75e86e28e")

        thin_ui = active_by_id["thin-local-ui-and-edge-bridge"]
        self.assertTrue(
            any("ollama serve" in item.lower() for item in thin_ui["deliverables"]),
            thin_ui["deliverables"],
        )

        self.assertNotIn("role-contracts-and-handoff-schemas", active_by_id)
        archived_108 = completed_by_id["role-contracts-and-handoff-schemas"]
        self.assertEqual(archived_108["status"], "completed")
        self.assertEqual(archived_108["pr_ref"], "#108")
        self.assertIs(archived_108["live_models_active"], True)
        deliverables_text = " ".join(archived_108["deliverables"])
        for marker in (
            "audit_verdict.json",
            "execution_plan.json",
            "session_kickoff_card.json",
            "artifact_diff_slice",
            "ephemeral_run_scratchpad",
        ):
            self.assertIn(marker, deliverables_text)

        selection = select_next_roadmap_slice(Path("."), include_in_progress=True)
        self.assertEqual(selection["errors"], [])
        self.assertIn(
            selection["selected_slice"]["priority_tier"], {"immediate", "near_term", "later"}
        )
        self.assertEqual(selection["selected_slice"]["status"], "planned")


if __name__ == "__main__":
    unittest.main()
