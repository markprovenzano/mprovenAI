"""Unit tests for dynamic roadmap prioritization and expanded catalog/secret onboarding."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from adapters import (
    REDACTED_SECRET_PLACEHOLDER,
    EnvSecretResolver,
    GenericCatalogModelAdapter,
    SecretResolverRegistry,
    build_guided_secret_ref,
    validate_model_onboarding_bundle,
    validate_secret_ref_setup,
)

from mprovenAI.harness.catalog_hygiene import (
    ROADMAP_COMPLETED_SCHEMA_PATH,
    ROADMAP_SCHEMA_PATH,
    load_catalog_payload,
    validate_catalog_entry_onboarding,
    validate_catalog_entry_onboarding_batch,
    validate_roadmap_archiving,
)
from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    module_boundary_check,
    static_security_scan,
)
from mprovenAI.harness.run_gates import check_catalog_integrity, run_gates_from_catalog
from mprovenAI.harness.runtime_policy import (
    load_roadmap_prioritization_policy,
    rank_roadmap_slices,
    score_roadmap_slice,
    select_next_roadmap_slice,
    validate_roadmap_prioritization_policy,
)


def _signal_sort_key(item: dict[str, Any], tie_breaker: str) -> tuple[Any, ...]:
    """Return the catalog ranking key: ready slices, then score, then the policy tie-break."""
    tie_val: int | str = (
        int(item["catalog_index"]) if tie_breaker == "catalog_order" else str(item["slice_id"])
    )
    return (1 if item["deferred"] else 0, -float(item["effective_score"]), tie_val)


def _assert_trigger_shape(test_case: unittest.TestCase, ranked: list[dict[str, Any]]) -> None:
    """Validate activation triggers when a ranked slice carries them."""
    for item in ranked:
        triggers = item.get("activation_triggers")
        if not isinstance(triggers, list):
            continue
        for trigger in triggers:
            test_case.assertIn(trigger["operator"], {">=", ">", "<=", "<", "=="})
            test_case.assertIsInstance(trigger["threshold"], int | float)
            test_case.assertNotIsInstance(trigger["threshold"], bool)


def _priority_signals(**overrides: Any) -> dict[str, Any]:
    """Build a complete priority_signals object with neutral defaults."""
    signals: dict[str, Any] = {
        "compounding_leverage": 0.0,
        "unblocks_count": 0.0,
        "risk_reduction": 0.0,
        "readiness": 0.0,
        "effort_inverse": 0.0,
        "priority_tier": "near_term",
    }
    signals.update(overrides)
    return signals


def _ranking_policy(weights: dict[str, float]) -> dict[str, Any]:
    """Build a schema-shaped prioritization policy for synthetic ranking fixtures."""
    return {
        "policy_version": "0.1.0",
        "eligible_statuses": ["planned", "in_progress"],
        "deferred_statuses": ["deferred"],
        "enforce_dependency_readiness": True,
        "dependency_blocked_penalty": 0.5,
        "weights": weights,
        "tie_breaker": "slice_id_asc",
    }


_LEVERAGE_WEIGHTS = {
    "compounding_leverage": 1.0,
    "unblocks_count": 0.0,
    "risk_reduction": 0.0,
    "readiness": 0.0,
    "effort_inverse": 0.0,
}
_RISK_WEIGHTS = {
    "compounding_leverage": 0.0,
    "unblocks_count": 0.0,
    "risk_reduction": 1.0,
    "readiness": 0.0,
    "effort_inverse": 0.0,
}


def _synthetic_slice(
    slice_id: str,
    *,
    status: str = "planned",
    dependencies: list[str] | None = None,
    signals: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a minimal in-memory slice for ranking and selection fixtures."""
    entry: dict[str, Any] = {
        "slice_id": slice_id,
        "status": status,
        "title": f"Synthetic {slice_id}",
        "dependencies": list(dependencies or []),
    }
    if signals is not None:
        entry["priority_signals"] = signals
    return entry


def _write_selection_stores(
    root: Path,
    slices: list[dict[str, Any]],
    weights: dict[str, float],
    completed_ids: list[str],
) -> tuple[Path, Path]:
    """Write temporary roadmap stores consumed by select_next_roadmap_slice."""
    active_path = root / "roadmap.json"
    completed_path = root / "roadmap_completed.json"
    active_path.write_text(
        json.dumps({"prioritization_policy": _ranking_policy(weights), "slices": slices}),
        encoding="utf-8",
    )
    completed_path.write_text(
        json.dumps({"completed_slices": [{"slice_id": slice_id} for slice_id in completed_ids]}),
        encoding="utf-8",
    )
    return active_path, completed_path


class TestDynamicRoadmapPrioritization(unittest.TestCase):
    """Verify catalog-driven scoring, dependency gating, and deferred separation."""

    def test_live_selection_returns_a_valid_result_and_separates_deferred_slices(self) -> None:
        """Live selection succeeds and keeps deferred slices out when include_deferred is false."""
        policy, policy_errors = load_roadmap_prioritization_policy()
        self.assertEqual(policy_errors, [])
        self.assertIn(policy["tie_breaker"], {"slice_id_asc", "catalog_order"})

        roadmap = json.loads(Path("catalogs/roadmap.json").read_text(encoding="utf-8"))
        open_ids = {
            entry["slice_id"]
            for entry in roadmap["slices"]
            if entry["status"] in {"planned", "in_progress"}
        }
        deferred_catalog_ids = {
            entry["slice_id"] for entry in roadmap["slices"] if entry["status"] == "deferred"
        }

        selection = select_next_roadmap_slice(Path("."))
        self.assertEqual(selection["errors"], [])
        self.assertEqual(selection["status"], "selected" if open_ids else "empty")
        ranked_ids = [item["slice_id"] for item in selection["ranked_slices"]]
        deferred_ids = {item["slice_id"] for item in selection["deferred_slices"]}
        self.assertTrue(set(ranked_ids).isdisjoint(deferred_ids))
        self.assertEqual(deferred_ids, deferred_catalog_ids)
        for item in selection["ranked_slices"]:
            self.assertNotEqual(item["status"], "deferred")
            self.assertFalse(item["deferred"])
        tie_breaker = str(policy["tie_breaker"])
        self.assertEqual(
            ranked_ids,
            [
                item["slice_id"]
                for item in sorted(
                    selection["ranked_slices"],
                    key=lambda item: _signal_sort_key(item, tie_breaker),
                )
            ],
        )
        _assert_trigger_shape(self, selection["ranked_slices"])
        if selection["status"] == "selected":
            selected = selection["selected_slice"]
            self.assertEqual(selected["slice_id"], ranked_ids[0])
            self.assertTrue(selected["slice_id"])
            self.assertIsInstance(selected["dependencies_satisfied"], bool)
            self.assertIsInstance(selected["effective_score"], float)
            self.assertFalse(selected["deferred"])
            self.assertNotEqual(selected["status"], "deferred")

        with_deferred = select_next_roadmap_slice(Path("."), include_deferred=True)
        self.assertEqual(with_deferred["errors"], [])
        deferred_ranked = with_deferred["ranked_slices"]
        self.assertEqual(
            [item["slice_id"] for item in deferred_ranked],
            [
                item["slice_id"]
                for item in sorted(
                    deferred_ranked,
                    key=lambda item: _signal_sort_key(item, tie_breaker),
                )
            ],
        )
        _assert_trigger_shape(self, deferred_ranked)
        non_deferred_ids = [item["slice_id"] for item in deferred_ranked if not item["deferred"]]
        self.assertEqual(non_deferred_ids, ranked_ids)
        self.assertEqual(
            {item["slice_id"] for item in deferred_ranked if item["deferred"]},
            deferred_catalog_ids,
        )

    def test_synthetic_ranking_ignores_static_order_and_changes_top_slice_on_weight_shift(
        self,
    ) -> None:
        """Reversing input order keeps rank, and shifting weights changes the top slice."""
        alpha = _synthetic_slice("alpha", signals=_priority_signals(compounding_leverage=1.0))
        beta = _synthetic_slice("beta", signals=_priority_signals(risk_reduction=1.0))
        leverage_policy = _ranking_policy(_LEVERAGE_WEIGHTS)
        forward_rank = rank_roadmap_slices(
            [beta, alpha],
            leverage_policy,
            include_in_progress=True,
            include_deferred=True,
        )
        reversed_rank = rank_roadmap_slices(
            [alpha, beta],
            leverage_policy,
            include_in_progress=True,
            include_deferred=True,
        )
        forward_ids = [item["slice_id"] for item in forward_rank]
        self.assertEqual(forward_ids, [item["slice_id"] for item in reversed_rank])
        self.assertEqual(forward_ids, ["alpha", "beta"])

        risk_ids = [
            item["slice_id"]
            for item in rank_roadmap_slices(
                [beta, alpha],
                _ranking_policy(_RISK_WEIGHTS),
                include_in_progress=True,
                include_deferred=True,
            )
        ]
        self.assertEqual(risk_ids, ["beta", "alpha"])
        self.assertNotEqual(forward_ids[0], risk_ids[0])

        hot_deferred = _synthetic_slice(
            "later",
            status="deferred",
            signals=_priority_signals(compounding_leverage=1.0, priority_tier="deferred"),
        )
        quiet_planned = _synthetic_slice(
            "soon",
            signals=_priority_signals(compounding_leverage=0.1),
        )
        hidden = rank_roadmap_slices([hot_deferred, quiet_planned], leverage_policy)
        shown = rank_roadmap_slices(
            [hot_deferred, quiet_planned],
            leverage_policy,
            include_deferred=True,
        )
        self.assertEqual([item["slice_id"] for item in hidden], ["soon"])
        self.assertEqual([item["slice_id"] for item in shown], ["soon", "later"])

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            pair = [beta, alpha]
            leverage_active, leverage_completed = _write_selection_stores(
                root, pair, _LEVERAGE_WEIGHTS, []
            )
            leverage_selected = select_next_roadmap_slice(
                Path("."),
                roadmap_path=leverage_active,
                completed_roadmap_path=leverage_completed,
            )
            risk_active, risk_completed = _write_selection_stores(root, pair, _RISK_WEIGHTS, [])
            risk_selected = select_next_roadmap_slice(
                Path("."),
                roadmap_path=risk_active,
                completed_roadmap_path=risk_completed,
            )
            self.assertEqual(leverage_selected["status"], "selected")
            self.assertEqual(leverage_selected["selected_slice"]["slice_id"], "alpha")
            self.assertEqual(risk_selected["selected_slice"]["slice_id"], "beta")
            self.assertNotEqual(
                leverage_selected["selected_slice"]["slice_id"],
                risk_selected["selected_slice"]["slice_id"],
            )

    def test_synthetic_dependency_unlock_changes_the_top_slice(self) -> None:
        """Completing a prerequisite promotes the dependent slice ahead of its sibling."""
        leverage_policy = _ranking_policy(_LEVERAGE_WEIGHTS)
        child = _synthetic_slice(
            "child",
            dependencies=["parent"],
            signals=_priority_signals(compounding_leverage=0.6),
        )
        sibling = _synthetic_slice(
            "sibling",
            signals=_priority_signals(compounding_leverage=0.3),
        )
        blocked = rank_roadmap_slices([child, sibling], leverage_policy)
        unlocked = rank_roadmap_slices(
            [child, sibling],
            leverage_policy,
            completed_slice_ids=["parent"],
        )
        self.assertEqual([item["slice_id"] for item in blocked], ["sibling", "child"])
        self.assertFalse(blocked[1]["dependencies_satisfied"])
        self.assertEqual(blocked[1]["unsatisfied_dependencies"], ["parent"])
        self.assertEqual([item["slice_id"] for item in unlocked], ["child", "sibling"])
        self.assertTrue(unlocked[0]["dependencies_satisfied"])

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            locked_slices = [child, sibling]
            blocked_active, blocked_completed = _write_selection_stores(
                root, locked_slices, _LEVERAGE_WEIGHTS, []
            )
            blocked_selected = select_next_roadmap_slice(
                Path("."),
                roadmap_path=blocked_active,
                completed_roadmap_path=blocked_completed,
            )
            open_active, open_completed = _write_selection_stores(
                root, locked_slices, _LEVERAGE_WEIGHTS, ["parent"]
            )
            open_selected = select_next_roadmap_slice(
                Path("."),
                roadmap_path=open_active,
                completed_roadmap_path=open_completed,
            )
            self.assertEqual(blocked_selected["selected_slice"]["slice_id"], "sibling")
            self.assertEqual(open_selected["selected_slice"]["slice_id"], "child")
            self.assertTrue(open_selected["selected_slice"]["dependencies_satisfied"])

    def test_prioritization_validation_blocks_bad_weights_and_deferred_tier_mismatch(self) -> None:
        """Invalid policy weights, bad tie-breaker, or deferred tier drift fail closed."""
        bad_policy = {
            "policy_version": "0.1.0",
            "eligible_statuses": ["planned"],
            "deferred_statuses": ["deferred"],
            "enforce_dependency_readiness": True,
            "dependency_blocked_penalty": 0.5,
            "weights": {
                "compounding_leverage": 0.5,
                "unblocks_count": 0.5,
                "risk_reduction": 0.5,
                "readiness": 0.0,
                "effort_inverse": 0.0,
            },
            "tie_breaker": "random_order",
        }
        bad_slice = {
            "slice_id": "5.99",
            "status": "deferred",
            "priority_signals": {
                "compounding_leverage": 0.5,
                "unblocks_count": 0.5,
                "risk_reduction": 0.5,
                "readiness": 0.5,
                "effort_inverse": 0.5,
                "priority_tier": "immediate",
            },
        }
        errors = validate_roadmap_prioritization_policy(bad_policy, [bad_slice])
        joined = " | ".join(errors)
        self.assertIn("sum to 1.0", joined)
        self.assertIn("tie_breaker", joined)
        self.assertIn("priority_tier='deferred'", joined)

        # roadmap_archiving_gate enforces prioritization_policy validity on synthetic catalogs.
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            broken_weights = {
                "compounding_leverage": 0.99,
                "unblocks_count": 0.5,
                "risk_reduction": 0.0,
                "readiness": 0.0,
                "effort_inverse": 0.0,
            }
            active_path, comp_path = _write_selection_stores(
                root,
                [_synthetic_slice("synth.1", signals=_priority_signals(compounding_leverage=0.4))],
                broken_weights,
                [],
            )
            gate_errs = validate_roadmap_archiving(
                Path("."),
                roadmap_path=active_path,
                completed_roadmap_path=comp_path,
                roadmap_schema_path=ROADMAP_SCHEMA_PATH,
                completed_schema_path=ROADMAP_COMPLETED_SCHEMA_PATH,
            )
            self.assertTrue(any("sum to 1.0" in err for err in gate_errs), gate_errs)

            sel_err = select_next_roadmap_slice(
                Path("."),
                roadmap_path=active_path,
                completed_roadmap_path=comp_path,
            )
            self.assertEqual(sel_err["status"], "error")
            self.assertTrue(sel_err["errors"])

        # score_roadmap_slice supports catalog_order tie-breaker cleanly.
        s1 = score_roadmap_slice({"slice_id": "5.b", "status": "planned"}, catalog_index=0)
        s2 = score_roadmap_slice({"slice_id": "5.a", "status": "planned"}, catalog_index=1)
        self.assertEqual(s1["effective_score"], s2["effective_score"])
        ranked_order = rank_roadmap_slices(
            [{"slice_id": "5.b", "status": "planned"}, {"slice_id": "5.a", "status": "planned"}],
            {"tie_breaker": "catalog_order"},
        )
        self.assertEqual([item["slice_id"] for item in ranked_order], ["5.b", "5.a"])


class TestExpandedModelToolSkillAndSecretOnboarding(unittest.TestCase):
    """Verify multi-slot model, tool, skill, and guided secret onboarding contracts."""

    def test_batch_onboarding_validates_local_cloud_models_tools_skills_and_secrets(self) -> None:
        """Batch onboarding admits cross-linked local/cloud models, tools, skills, and secrets."""
        models_data, _err = load_catalog_payload(Path("catalogs/models.json"))
        assert models_data is not None
        base_local = json.loads(json.dumps(models_data["models"][0]))
        base_cloud = json.loads(json.dumps(models_data["models"][2]))

        new_cloud_slot = {
            **base_cloud,
            "model_id": "cloud_partner_reasoning_slot",
            "secret_ref": "secret://local_env/workspace/partner_reasoning_key",
            "fallback_chain": ["local_ollama_qwen3_8_27b"],
            "delegation_tier": "complex_reasoning",
            "status": "planned",
        }
        new_local_slot = {
            **base_local,
            "model_id": "local_secondary_gpu_slot",
            "endpoint_url": "http://localhost:11435/v1",
            "fallback_chain": ["cloud_partner_reasoning_slot"],
            "delegation_tier": "routine_local",
            "status": "planned",
        }
        new_tool = {
            "tool_id": "mcp-catalog-verifier",
            "category": "catalog_validation",
            "adapter_type": "mcp_server",
            "mcp_server": "catalog_verifier_mcp",
            "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
            "output_schema": {"type": "object", "properties": {"valid": {"type": "boolean"}}},
            "return_truncation_limit": 4096,
            "mutability": "read_only",
            "reversible": True,
            "requires_confirmation": False,
            "timeout_ms": 10000,
            "retry_policy": {"max_retries": 0, "backoff_strategy": "none", "base_delay_ms": 0},
            "cacheable": True,
            "supports_offline": True,
            "license": "MIT",
            "install_hint": "Configure catalog_verifier_mcp in isolated user configuration",
            "capability_tags": ["mcp_tool", "catalog_hygiene"],
            "secret_ref": None,
            "delegation_tier": "routine_local",
            "rate_limit": {"requests_per_minute": 60, "burst_limit": 10},
            "status": "planned",
            "description": "Reusable MCP catalog verifier validating candidate onboarding records.",
        }
        new_skill = {
            "skill_id": "multi-tier-onboarding-check",
            "description": "Verify candidate local and cloud slots with reusable onboarding tools.",
            "file_path": None,
            "is_core": False,
            "purpose": "Confirm newly onboarded local and cloud slots satisfy strict contracts.",
            "context_requirements": ["Read only projected candidate metadata and schema rules."],
            "output_contract": ["Emit one schema-valid onboarding summary card."],
            "exit_condition": "All candidate entries pass deterministic onboarding verification.",
            "applies_to_harnesses": ["dev"],
            "status": "planned",
            "version": "0.1.0",
            "output_schema": "catalogs/schemas/step_decision.json",
            "min_context_tokens": 1024,
            "rl_priority_weight": 0.85,
            "required_capabilities": ["json_schema_strict"],
            "preferred_context_tier": "small",
            "min_privacy_tier": "local_only",
            "delegation_tier": "routine_local",
            "required_tools": ["mcp-catalog-verifier"],
            "schema_maturity": "provisional",
            "steps": ["onboarding"],
        }
        new_secret_adapter = {
            "id": "onepassword_cli",
            "adapter_type": "password_manager",
            "supports_rotation": False,
            "tenant_scope": "user",
            "ref_scheme": "secret://",
            "allowed_environments": ["local"],
            "schema_maturity": "provisional",
            "status": "planned",
            "description": "User-owned 1Password CLI adapter keeping API keys outside Git.",
        }

        batch = [
            {
                "target_catalog": "models.json",
                "entry_id": "cloud_partner_reasoning_slot",
                "target_status": "planned",
                "entry_kind": "model",
                "delegation_tier": "complex_reasoning",
                "entry_payload": new_cloud_slot,
                "secret_setup": {
                    "secret_ref": "secret://local_env/workspace/partner_reasoning_key",
                    "adapter_id": "local_env",
                    "target_environments": ["local", "github"],
                    "external_store_confirmed": True,
                    "redaction_verified": True,
                },
                "validation_expectations": {
                    "requires_endpoint_probe": True,
                    "requires_secret_resolution": True,
                    "requires_schema_roundtrip": True,
                    "supports_offline": False,
                },
                "provenance": {"submitted_by": "developer", "source": "guided_setup"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            },
            {
                "target_catalog": "models.json",
                "entry_id": "local_secondary_gpu_slot",
                "target_status": "planned",
                "entry_kind": "model",
                "delegation_tier": "routine_local",
                "entry_payload": new_local_slot,
                "secret_setup": {
                    "secret_ref": None,
                    "adapter_id": None,
                    "target_environments": ["local"],
                    "external_store_confirmed": True,
                    "redaction_verified": True,
                },
                "provenance": {"submitted_by": "developer", "source": "user_onboarding"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            },
            {
                "target_catalog": "tools.json",
                "entry_id": "mcp-catalog-verifier",
                "target_status": "planned",
                "entry_kind": "tool",
                "delegation_tier": "routine_local",
                "entry_payload": new_tool,
                "provenance": {"submitted_by": "developer", "source": "batch_onboarding"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            },
            {
                "target_catalog": "skills.json",
                "entry_id": "multi-tier-onboarding-check",
                "target_status": "planned",
                "entry_kind": "skill",
                "delegation_tier": "routine_local",
                "entry_payload": new_skill,
                "provenance": {"submitted_by": "developer", "source": "batch_onboarding"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            },
            {
                "target_catalog": "secrets.json",
                "entry_id": "onepassword_cli",
                "target_status": "planned",
                "entry_kind": "secret_adapter",
                "entry_payload": new_secret_adapter,
                "provenance": {"submitted_by": "developer", "source": "guided_setup"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            },
        ]

        outcome = validate_catalog_entry_onboarding_batch(batch)
        self.assertEqual(outcome["status"], "validated", outcome["errors"])
        self.assertEqual(outcome["validated_count"], 5)
        self.assertEqual(outcome["blocked_count"], 0)

        # Duplicate entry inside a batch and empty batches block cleanly.
        dup_outcome = validate_catalog_entry_onboarding_batch([batch[2], batch[2]])
        self.assertEqual(dup_outcome["status"], "blocked")
        self.assertTrue(any("duplicate" in err for err in dup_outcome["errors"]))
        self.assertEqual(validate_catalog_entry_onboarding_batch([])["status"], "blocked")

    def test_onboarding_blocks_unsafe_secrets_missing_mcp_and_unknown_skill_tools(self) -> None:
        """Misaligned secret_setup, raw secrets, missing mcp_server, and bad tools block."""
        models_data, _err = load_catalog_payload(Path("catalogs/models.json"))
        assert models_data is not None
        cand_cloud = json.loads(json.dumps(models_data["models"][2]))
        cand_cloud["model_id"] = "cloud_bad_secret_setup"
        cand_cloud["secret_ref"] = "secret://os_keyring/workspace/key_name"

        bad_secret_setup = validate_catalog_entry_onboarding(
            {
                "target_catalog": "models.json",
                "entry_id": "cloud_bad_secret_setup",
                "target_status": "planned",
                "entry_payload": cand_cloud,
                "secret_setup": {
                    "secret_ref": "secret://os_keyring/workspace/key_name",
                    "adapter_id": "openbao",
                    "target_environments": ["github"],
                    "external_store_confirmed": False,
                    "redaction_verified": False,
                },
                "provenance": {"submitted_by": "developer", "source": "guided_setup"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            }
        )
        self.assertEqual(bad_secret_setup["status"], "blocked")
        joined = " | ".join(bad_secret_setup["errors"])
        self.assertIn("external_store_confirmed=true", joined)
        self.assertIn("redaction_verified=true", joined)
        self.assertIn("differs from URI", joined)
        self.assertIn("excludes environment 'github'", joined)

        bad_tool = validate_catalog_entry_onboarding(
            {
                "target_catalog": "tools.json",
                "entry_id": "broken-mcp-tool",
                "target_status": "planned",
                "entry_payload": {
                    "tool_id": "broken-mcp-tool",
                    "category": "inspection",
                    "adapter_type": "mcp_server",
                    "mcp_server": None,
                    "input_schema": {},
                    "output_schema": {},
                    "return_truncation_limit": 1024,
                    "mutability": "read_only",
                    "reversible": True,
                    "requires_confirmation": False,
                    "timeout_ms": 5000,
                    "retry_policy": {
                        "max_retries": 0,
                        "backoff_strategy": "none",
                        "base_delay_ms": 0,
                    },
                    "cacheable": True,
                    "secret_ref": "secret://unknown_vault/scope/key",
                    "rate_limit": {"requests_per_minute": 0, "burst_limit": 0},
                    "status": "planned",
                    "description": "Candidate MCP tool missing server binding.",
                },
                "provenance": {"submitted_by": "developer", "source": "manual_pr"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            }
        )
        self.assertEqual(bad_tool["status"], "blocked")
        tool_joined = " | ".join(bad_tool["errors"])
        self.assertIn("requires non-blank mcp_server", tool_joined)
        self.assertIn("unknown_vault", tool_joined)

        bad_skill = validate_catalog_entry_onboarding(
            {
                "target_catalog": "skills.json",
                "entry_id": "skill-missing-tool",
                "target_status": "planned",
                "entry_payload": {
                    "skill_id": "skill-missing-tool",
                    "description": "Skill referencing nonexistent tool.",
                    "file_path": None,
                    "is_core": False,
                    "purpose": "Test cross-catalog tool check.",
                    "context_requirements": ["Read projected slice only."],
                    "exit_condition": "Validation blocks unknown tool references.",
                    "applies_to_harnesses": ["dev"],
                    "required_tools": ["nonexistent-tool-id"],
                    "status": "planned",
                },
                "provenance": {"submitted_by": "developer", "source": "manual_pr"},
                "onboarding_stage": "candidate",
                "schema_maturity": "provisional",
            }
        )
        self.assertEqual(bad_skill["status"], "blocked")
        self.assertTrue(any("nonexistent-tool-id" in err for err in bad_skill["errors"]))


class TestGuidedSecretAndAdapterOnboardingValidation(unittest.TestCase):
    """Verify EnvSecretResolver, guided secret setup checks, and multi-slot adapter readiness."""

    def test_env_secret_resolver_and_guided_secret_validation_keep_raw_keys_redacted(self) -> None:
        """EnvSecretResolver resolves ephemeral env keys and redacts raw values everywhere."""
        secrets_catalog = json.loads(Path("catalogs/secrets.json").read_text(encoding="utf-8"))
        ref = build_guided_secret_ref(
            "local_env",
            "workspace",
            "cloud_fast_api_key",
            secrets_catalog=secrets_catalog,
        )
        self.assertEqual(ref, "secret://local_env/workspace/cloud_fast_api_key")

        synthetic_secret = "".join(["sk-proj-", "Z" * 24])
        fake_env: dict[str, str] = {}
        resolver = EnvSecretResolver(env_getter=fake_env.get)
        expected_var = resolver.expected_env_var(ref)
        self.assertEqual(expected_var, "MPROVENAI_SECRET_WORKSPACE_CLOUD_FAST_API_KEY")

        # Probe fails cleanly with actionable env var hint when unset.
        unset_res = validate_secret_ref_setup(
            ref,
            secrets_catalog=secrets_catalog,
            secret_resolver=resolver,
            environment="local",
            probe_resolve=True,
        )
        self.assertFalse(unset_res.ready)
        self.assertFalse(unset_res.resolved)
        self.assertTrue(unset_res.setup_steps)
        self.assertIn(expected_var, " ".join(unset_res.errors))

        # Populate ephemeral env -> probe succeeds while raw secret stays hidden.
        fake_env[expected_var] = synthetic_secret
        ok_res = validate_secret_ref_setup(
            ref,
            secrets_catalog=secrets_catalog,
            secret_resolver=resolver,
            environment="local",
            probe_resolve=True,
        )
        self.assertTrue(ok_res.ready)
        self.assertTrue(ok_res.resolved)
        self.assertNotIn(synthetic_secret, repr(ok_res))

        secret_val = resolver.resolve(ref, environment="local")
        self.assertEqual(str(secret_val), REDACTED_SECRET_PLACEHOLDER)
        self.assertNotIn(synthetic_secret, repr(secret_val))
        self.assertEqual(secret_val.reveal(), synthetic_secret)

        # Accidentally passing a raw API key instead of secret:// is blocked and redacted.
        raw_key_res = validate_secret_ref_setup(
            synthetic_secret,
            secrets_catalog=secrets_catalog,
            secret_resolver=resolver,
        )
        self.assertFalse(raw_key_res.ready)
        self.assertEqual(raw_key_res.secret_ref, REDACTED_SECRET_PLACEHOLDER)
        self.assertNotIn(synthetic_secret, repr(raw_key_res))

        # Unknown secret adapter fails build_guided_secret_ref cleanly.
        with self.assertRaises(ValueError):
            build_guided_secret_ref("missing_backend", "ws", "k", secrets_catalog=secrets_catalog)

    def test_multi_slot_adapter_onboarding_bundle_and_boundaries(self) -> None:
        """GenericCatalogModelAdapter validates local and cloud model slots with zero hardcoding."""
        models_catalog, _err = load_catalog_payload(Path("catalogs/models.json"))
        assert models_catalog is not None
        secrets_catalog = json.loads(Path("catalogs/secrets.json").read_text(encoding="utf-8"))
        adapter = GenericCatalogModelAdapter.for_catalog_models(models_catalog)

        fake_env = {
            "MPROVENAI_SECRET_WORKSPACE_CLOUD_FAST_API_KEY": "".join(["sk-proj-", "Q" * 24]),
        }
        registry = SecretResolverRegistry(
            [EnvSecretResolver(env_getter=fake_env.get)],
            secrets_catalog=secrets_catalog,
        )

        by_id = {entry["model_id"]: entry for entry in models_catalog["models"]}
        local_slot = by_id["local_openai_compatible_workstation"]
        cloud_slot = {
            **by_id["cloud_fast_routine_routed"],
            "endpoint_url": "https://proxy.example.internal/v1",
        }

        single_report = adapter.check_slot_onboarding_readiness(
            cloud_slot,
            secret_resolver=registry,
            secrets_catalog=secrets_catalog,
            environment="local",
            probe_secret=True,
        )
        self.assertTrue(single_report["ready"], single_report["issues"])
        self.assertTrue(single_report["secret_resolved"])

        bundle = validate_model_onboarding_bundle(
            [local_slot, cloud_slot],
            adapters=adapter,
            secret_resolver=registry,
            secrets_catalog=secrets_catalog,
            environment="local",
            probe_secrets=True,
        )
        self.assertEqual(bundle["status"], "ready", bundle)
        self.assertEqual(
            bundle["ready_slots"],
            ["local_openai_compatible_workstation", "cloud_fast_routine_routed"],
        )

        # Verify architectural boundaries, complexity cap, security scan, and domain gates.
        self.assertEqual(module_boundary_check(Path(".")), [])
        scoped_py = [
            Path("src/mprovenAI/harness/runtime_policy.py"),
            Path("adapters/onboarding.py"),
            *sorted(Path("src/mprovenAI/harness/policy").glob("*.py")),
        ]
        self.assertEqual(complexity_cap_check(scoped_py, max_complexity=10), [])
        self.assertEqual(static_security_scan(scoped_py), [])
        self.assertFalse(check_catalog_integrity())
        self.assertFalse(
            run_gates_from_catalog(
                only_check_ids=(
                    "model_activation_gate",
                    "catalog_integrity_check",
                    "module_boundary_check",
                )
            )
        )


if __name__ == "__main__":
    unittest.main()
