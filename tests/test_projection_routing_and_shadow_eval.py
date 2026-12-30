"""Unit tests for Milestone 5 Slice 5.4: pure projection config, selectable options, routing."""

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from mprovenAI.harness.code_checks import module_boundary_check
from mprovenAI.harness.gates import projected_payload_history_hits
from mprovenAI.harness.harness import load_state, run_loop, run_step
from mprovenAI.harness.routing import (
    evaluate_shadow_routing,
    load_models_catalog,
    load_routers_catalog,
    resolve_context_tier,
    resolve_router_entry,
    route_from_catalogs,
    select_route,
)
from mprovenAI.harness.runtime_policy import (
    INPUT_FORMATS_CATALOG_PATH,
    RL_TRAJECTORY_SCHEMA_PATH,
    ROADBLOCK_SCHEMA_PATH,
    load_input_formats_catalog,
    redact_secret_text,
)
from mprovenAI.harness.validate import (
    LEDGER_SCHEMA_PATH,
    build_step_decision,
    load_schema,
    validate_payload,
)
from mprovenAI.projection import (
    LEDGER_SLICE_FIELDS,
    estimate_token_count,
    project_context,
    project_ledger_slice,
    render_projected_prompt,
    resolve_slice_config,
)


def _synthetic_model(  # noqa: PLR0913
    model_id: str,
    *,
    tier: str = "balanced",
    context_tier: str = "medium",
    max_input_tokens: int = 32768,
    privacy_tier: str = "cloud_zero_retention",
    latency_p95_ms: int = 1200,
    cost_per_1m_input: float = 0.0,
    cost_per_1m_output: float = 0.0,
    capabilities: list[str] | None = None,
    fallback_chain: list[str] | None = None,
    rl_prior_weight: float = 0.5,
    schema_adherence_rate: float = 0.9,
    gate_pass_rate: float = 0.9,
    allowed_harness_types: list[str] | None = None,
    status: str = "active",
) -> dict[str, Any]:
    """Construct a synthetic provider-agnostic model catalog entry for deterministic tests."""
    return {
        "model_id": model_id,
        "provider": "synthetic_runtime",
        "adapter_type": "openai_compatible",
        "endpoint_url": None,
        "fallback_chain": list(fallback_chain or []),
        "context_window": max_input_tokens + 4096,
        "max_input_tokens": max_input_tokens,
        "max_output_tokens": 4096,
        "context_tier": context_tier,
        "supports_structured_outputs": True,
        "supports_tool_calling": True,
        "supports_vision": False,
        "supports_streaming": True,
        "supports_prompt_caching": True,
        "reasoning_effort": "none",
        "cost_per_1m_input": cost_per_1m_input,
        "cost_per_1m_output": cost_per_1m_output,
        "cost_per_1m_cached_input": 0.0,
        "latency_p95_ms": latency_p95_ms,
        "tier": tier,
        "privacy_tier": privacy_tier,
        "rl_prior_weight": rl_prior_weight,
        "rpm_limit": 60,
        "tpm_limit": 100000,
        "temperature": 0.0,
        "top_p": 1.0,
        "stop_sequences": [],
        "timeout_seconds": 60,
        "capabilities": list(capabilities or ["code_generation", "json_schema_strict"]),
        "quota_policy": {
            "daily_token_limit": 1000000,
            "monthly_budget_usd": 0.0 if tier == "local" else 50.0,
            "daily_request_limit": 1000,
            "quota_source": "local_tracker",
        },
        "eval_priors": {
            "schema_adherence_rate": schema_adherence_rate,
            "gate_pass_rate": gate_pass_rate,
            "sample_count": 20,
            "last_evaluated_at": "2026-12-06T00:00:00Z",
        },
        "allowed_harness_types": list(allowed_harness_types or ["dev", "prod"]),
        "secret_ref": None,
        "schema_maturity": "provisional",
        "status": status,
        "description": f"Synthetic slot {model_id}.",
    }


def _synthetic_router(  # noqa: PLR0913
    router_id: str = "synthetic_router",
    *,
    router_type: str = "deterministic_rule",
    confidence_threshold: float = 1.0,
    tie_breaker_rule: str = "first_catalog_order",
    budget_cap_usd: float = 10.0,
    max_latency_ms: int = 10000,
    selection_rules: list[dict[str, Any]] | None = None,
    scoring_weights: dict[str, float] | None = None,
    quota_degradation_policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct a synthetic router catalog entry for deterministic tests."""
    return {
        "router_id": router_id,
        "router_type": router_type,
        "adapter_type": "builtin_python",
        "confidence_threshold": confidence_threshold,
        "default_fallback_target": "synthetic_fallback",
        "tie_breaker_rule": tie_breaker_rule,
        "visible_fields": ["phase", "artifacts", "attempt_counts"],
        "max_parallel_targets": 1,
        "budget_cap_usd": budget_cap_usd,
        "max_latency_ms": max_latency_ms,
        "context_tier_routing": True,
        "context_tier_bounds": {
            "small_max_tokens": 4096,
            "medium_max_tokens": 16384,
            "large_max_tokens": 100000,
        },
        "selection_rules": list(selection_rules or []),
        "scoring_weights": dict(
            scoring_weights
            or {
                "quality": 0.35,
                "cost": 0.2,
                "latency": 0.15,
                "quota_headroom": 0.15,
                "rl_prior": 0.15,
            }
        ),
        "quota_degradation_policy": dict(
            quota_degradation_policy
            or {
                "low_headroom_ratio": 0.2,
                "downgrade_priorities": ["low", "normal"],
                "fallback_tier": "local",
            }
        ),
        "rl_policy": {
            "enabled": False,
            "algorithm": "none",
            "exploration_epsilon": 0.0,
            "reward_metric": "gate_pass_rate",
            "update_cadence_steps": 50,
            "shadow_mode": True,
            "log_counterfactuals": True,
            "min_propensity": 0.05,
            "policy_version": "0.1.0",
        },
        "log_routing_rationale": True,
        "cache_routing_decision": True,
        "status": "active",
        "description": f"Synthetic router {router_id}.",
    }


class TestPureProjectionConfigAndPurity(unittest.TestCase):
    """Verify pure caller-supplied input_formats projection config and strict layer purity."""

    def test_projection_package_remains_pure_under_module_boundary_check(self) -> None:
        """src/mprovenAI/projection/ has zero harness, skill, adapter, I/O, or network imports."""
        self.assertEqual(module_boundary_check(), [])

    def test_input_format_config_controls_fields_list_bounds_redaction_and_retry(self) -> None:
        """Caller-supplied catalogs/input_formats.json profiles configure pure projection."""
        formats, errors = load_input_formats_catalog(INPUT_FORMATS_CATALOG_PATH)
        self.assertEqual(errors, [])
        self.assertTrue(
            {
                "compact_phase_slice",
                "minimal_ledger_slice",
                "expanded_retry_slice",
                "audit_review_slice",
            }.issubset(formats.keys())
        )

        fake_secret = "".join(["AKIA", "0123456789ABCDEF"])
        source_state: dict[str, Any] = {
            "phase": "REVIEW",
            "open_questions": [f"Q{idx}" for idx in range(15)],
            "artifacts": [f"artifact_{idx}.json" for idx in range(15)],
            "attempt_counts": {"init": 2},
            "audit_log": [{"phase_delta": "INIT", "handoff_summary": "excluded"}],
            "conversation_history": ["raw turn excluded"],
        }

        # compact_phase_slice keeps only phase and drops retry_context when disabled.
        compact = project_ledger_slice(
            source_state,
            "init",
            input_format=formats["compact_phase_slice"],
            retry_context={"attempt": 2, "previous_error": "ignored on compact"},
        )
        self.assertEqual(compact["input_format_id"], "compact_phase_slice")
        self.assertEqual(compact["ledger_slice"], {"phase": "REVIEW"})
        self.assertNotIn("retry_context", compact)

        # minimal_ledger_slice bounds list lengths to max_list_items (10) and strips history.
        minimal = project_ledger_slice(
            source_state,
            "init",
            input_format=formats["minimal_ledger_slice"],
        )
        self.assertEqual(set(minimal["ledger_slice"].keys()), set(LEDGER_SLICE_FIELDS))
        self.assertEqual(len(minimal["ledger_slice"]["open_questions"]), 10)
        self.assertEqual(projected_payload_history_hits(minimal), [])

        # expanded_retry_slice hydrates whitelisted retry_context, redacts secrets, drops extras.
        retry_projected = project_ledger_slice(
            source_state,
            "init",
            input_format=formats["expanded_retry_slice"],
            retry_context={
                "attempt": 2,
                "previous_error": f"schema failed near {fake_secret}",
                "failure_ids": ["schema_extra_field"],
                "input_format_id": "expanded_retry_slice",
                "conversation_history": ["must be stripped"],
            },
            redactor=redact_secret_text,
        )
        self.assertIn("retry_context", retry_projected)
        self.assertNotIn("conversation_history", retry_projected["retry_context"])
        self.assertNotIn(fake_secret, retry_projected["retry_context"]["previous_error"])
        self.assertIn("[REDACTED]", retry_projected["retry_context"]["previous_error"])
        prompt = render_projected_prompt(retry_projected)
        self.assertIn("Retry: attempt=2", prompt)
        self.assertNotIn(fake_secret, prompt)

        # Misconfigured input_format attempting to expose audit_log or history stays filtered.
        unsafe_format = {
            **formats["minimal_ledger_slice"],
            "allowed_ledger_fields": ["phase", "audit_log", "conversation_history"],
        }
        filtered = project_ledger_slice(source_state, "init", input_format=unsafe_format)
        self.assertEqual(list(filtered["ledger_slice"].keys()), ["phase"])

    def test_markdown_serialization_drop_oldest_and_prioritize_errors_truncation(self) -> None:
        """Projection honors markdown_structured, drop_oldest, comment stripping, and token cap."""
        formats, _ = load_input_formats_catalog(INPUT_FORMATS_CATALOG_PATH)
        state = {
            "phase": "AUDIT",
            "open_questions": [f"item_{idx}" for idx in range(8)],
            "artifacts": ["# comment line\nreal_artifact.json"],
            "attempt_counts": {"audit": 1},
        }
        drop_format = {
            **formats["minimal_ledger_slice"],
            "max_list_items": 3,
            "truncation_policy": "drop_oldest",
            "strip_comments": True,
        }
        dropped = project_ledger_slice(state, "audit", input_format=drop_format)
        self.assertEqual(dropped["ledger_slice"]["open_questions"], ["item_5", "item_6", "item_7"])
        self.assertEqual(dropped["ledger_slice"]["artifacts"], ["real_artifact.json"])

        md_prompt = project_context(
            state,
            "audit",
            skill_names=("compact-handoff",),
            input_format=formats["audit_review_slice"],
        )
        self.assertIn("## Step\naudit", md_prompt)
        self.assertIn("## Ledger Slice", md_prompt)
        self.assertIn("## Skills", md_prompt)

        tight_retry_format = {
            **formats["expanded_retry_slice"],
            "max_context_tokens": 25,
            "truncation_policy": "prioritize_errors",
        }
        long_state = {
            "phase": "INIT",
            "open_questions": ["Long open question payload " * 10],
            "artifacts": ["very_long_artifact_name_" * 8],
            "attempt_counts": {"init": 2},
        }
        bounded = project_context(
            long_state,
            "init",
            input_format=tight_retry_format,
            retry_context={"attempt": 2, "previous_error": "missing field"},
        )
        self.assertLessEqual(estimate_token_count(bounded), 25)
        self.assertIn("missing field", bounded)
        self.assertEqual(resolve_slice_config(None)["allowed_ledger_fields"], ("phase",))


class TestSelectableCatalogTradeOffOptions(unittest.TestCase):
    """Verify selectable roadblock persistence modes and projection/retry catalog profiles."""

    def test_roadblock_persistence_modes_operate_declaratively_across_all_options(self) -> None:
        """Caller or goal selects ledger_embedded, companion_jsonl, dual, or callback_only."""
        rb_schema = load_schema(ROADBLOCK_SCHEMA_PATH)
        ledger_schema = load_schema(LEDGER_SCHEMA_PATH)
        traj_schema = load_schema(RL_TRAJECTORY_SCHEMA_PATH)

        def flagging_handler(_slice: dict[str, Any]) -> dict[str, Any]:
            return {
                "phase_delta": "INIT_COMPLETE",
                "artifacts_added": [],
                "handoff_summary": "Outcome: surfaced disagreement for storage mode test.",
                "disagreement_flags": [
                    {
                        "source": "adversarial_review",
                        "summary": "Review trade-off between ledger and jsonl persistence.",
                        "severity": "medium",
                        "requires_ratchet": True,
                    }
                ],
            }

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)

            # 1. companion_jsonl writes JSONL log and sets roadblocks_log_ref without embedding.
            l_jsonl = root / "jsonl" / "current.json"
            res_jsonl = run_step(
                ledger_path=l_jsonl,
                skill_names=(),
                handler=flagging_handler,
                goal={"complexity": "standard", "roadblock_persistence_mode": "companion_jsonl"},
            )
            self.assertEqual(res_jsonl["status"], "committed")
            self.assertEqual(res_jsonl["roadblock_persistence_mode"], "companion_jsonl")
            disk_jsonl = load_state(l_jsonl)
            self.assertEqual(validate_payload(disk_jsonl, ledger_schema), [])
            self.assertNotIn("roadblocks", disk_jsonl)
            self.assertTrue(disk_jsonl.get("roadblocks_log_ref"))
            log_file = Path(disk_jsonl["roadblocks_log_ref"])
            self.assertTrue(log_file.is_file())
            logged = [
                json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(logged), 1)
            self.assertEqual(validate_payload(logged[0], rb_schema), [])

            # 2. dual_ledger_and_jsonl writes BOTH embedded summaries and companion JSONL.
            l_dual = root / "dual" / "current.json"
            res_dual = run_step(
                ledger_path=l_dual,
                skill_names=(),
                handler=flagging_handler,
                roadblock_persistence_mode="dual_ledger_and_jsonl",
            )
            self.assertEqual(res_dual["status"], "committed")
            disk_dual = load_state(l_dual)
            self.assertEqual(validate_payload(disk_dual, ledger_schema), [])
            self.assertEqual(len(disk_dual["roadblocks"]), 1)
            self.assertTrue(Path(disk_dual["roadblocks_log_ref"]).is_file())

            # 3. callback_only emits to callback and keeps Ledger free of roadblocks fields.
            seen_cb: list[dict[str, Any]] = []
            l_cb = root / "cb" / "current.json"
            res_cb = run_step(
                ledger_path=l_cb,
                skill_names=(),
                handler=flagging_handler,
                roadblock_persistence_mode="callback_only",
                roadblock_callback=lambda rec: seen_cb.append(dict(rec)),
            )
            self.assertEqual(res_cb["status"], "committed")
            self.assertEqual(len(seen_cb), 1)
            disk_cb = load_state(l_cb)
            self.assertNotIn("roadblocks", disk_cb)
            self.assertNotIn("roadblocks_log_ref", disk_cb)
            self.assertEqual(validate_payload(res_cb["telemetry_events"][0], traj_schema), [])
            self.assertEqual(
                res_cb["telemetry_events"][0]["roadblock_persistence_mode"],
                "callback_only",
            )

            # 4. Blocked step in companion_jsonl writes redacted JSONL while preserving disk Ledger.
            fake_secret = "".join(["AKIA", "0123456789ABCDEF"])
            l_blocked = root / "blocked" / "current.json"
            custom_log = root / "blocked" / "queue.jsonl"
            res_blocked = run_step(
                step_name=f"do not leak {fake_secret}",
                ledger_path=l_blocked,
                skill_names=(),
                roadblock_persistence_mode="companion_jsonl",
                roadblock_log_path=custom_log,
            )
            self.assertEqual(res_blocked["status"], "blocked")
            self.assertFalse(l_blocked.exists())
            self.assertTrue(custom_log.is_file())
            raw_queue = custom_log.read_text(encoding="utf-8")
            self.assertNotIn(fake_secret, raw_queue)
            self.assertIn("[REDACTED]", raw_queue)

            # 5. Unknown or disallowed persistence mode fails closed cleanly.
            bad_mode = run_step(
                ledger_path=root / "bad_mode.json",
                skill_names=(),
                roadblock_persistence_mode="unsupported_storage",
            )
            self.assertEqual(bad_mode["status"], "blocked")
            self.assertIn("roadblock persistence policy failed", bad_mode["reason"])

    def test_run_step_selects_input_format_profile_and_fails_closed_on_unknown(self) -> None:
        """Selecting minimal_ledger_slice vs compact_phase_slice changes handler slice cleanly."""
        seen: list[dict[str, Any]] = []
        source_state = {
            "phase": "INIT",
            "open_questions": ["Verify projection profile"],
            "artifacts": ["catalogs/input_formats.json"],
            "attempt_counts": {"init": 1},
            "audit_log": [],
        }

        def recording_handler(ledger_slice: dict[str, Any]) -> dict[str, Any]:
            seen.append(dict(ledger_slice))
            return build_step_decision(
                phase_delta="INIT_COMPLETE",
                handoff_summary="Outcome: verified selectable projection profile.",
            )

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            res = run_step(
                state=source_state,
                ledger_path=root / "min.json",
                skill_names=(),
                handler=recording_handler,
                goal={"complexity": "standard", "input_format_id": "minimal_ledger_slice"},
            )
            self.assertEqual(res["status"], "committed")
            self.assertEqual(res["input_format_id"], "minimal_ledger_slice")
            self.assertEqual(set(seen[0].keys()), set(LEDGER_SLICE_FIELDS))
            self.assertEqual(res["telemetry_events"][0]["input_format_id"], "minimal_ledger_slice")

            missing_fmt = run_step(
                ledger_path=root / "missing.json",
                skill_names=(),
                input_format_id="nonexistent_format",
            )
            self.assertEqual(missing_fmt["status"], "blocked")
            self.assertIn("input_format selection failed", missing_fmt["reason"])


class TestCatalogDrivenRoutingAndQuotaSelection(unittest.TestCase):
    """Verify catalog-driven routing over capabilities, context, privacy, cost, latency, quotas."""

    def test_synthetic_catalogs_drive_all_routing_rules_without_hardcoded_names(self) -> None:
        """Routing evaluates arbitrary synthetic model and router IDs strictly from JSON data."""
        models = [
            _synthetic_model(
                "slot_local_small",
                tier="local",
                context_tier="small",
                max_input_tokens=4096,
                privacy_tier="local_only",
                latency_p95_ms=500,
                capabilities=["fast_triage", "json_schema_strict"],
                rl_prior_weight=0.4,
            ),
            _synthetic_model(
                "slot_cloud_primary",
                tier="reasoning",
                context_tier="large",
                max_input_tokens=100000,
                privacy_tier="cloud_zero_retention",
                latency_p95_ms=3000,
                cost_per_1m_input=5.0,
                cost_per_1m_output=15.0,
                capabilities=["extended_reasoning", "code_generation", "json_schema_strict"],
                fallback_chain=["slot_cloud_backup", "slot_local_medium"],
                rl_prior_weight=0.8,
                schema_adherence_rate=0.98,
                gate_pass_rate=0.96,
            ),
            _synthetic_model(
                "slot_cloud_backup",
                tier="balanced",
                context_tier="large",
                max_input_tokens=100000,
                privacy_tier="cloud_zero_retention",
                latency_p95_ms=2000,
                cost_per_1m_input=1.0,
                cost_per_1m_output=3.0,
                capabilities=["extended_reasoning", "code_generation", "json_schema_strict"],
                rl_prior_weight=0.6,
                schema_adherence_rate=0.92,
                gate_pass_rate=0.90,
            ),
            _synthetic_model(
                "slot_local_medium",
                tier="local",
                context_tier="medium",
                max_input_tokens=16384,
                privacy_tier="local_only",
                latency_p95_ms=1000,
                capabilities=["code_generation", "json_schema_strict"],
                rl_prior_weight=0.5,
            ),
        ]
        router = _synthetic_router(
            "custom_rule_router",
            selection_rules=[
                {
                    "rule_id": "rule_high_stakes",
                    "priority_order": 1,
                    "when_complexity": ["high_stakes"],
                    "when_priority": ["high", "critical"],
                    "target_slots": ["slot_cloud_primary"],
                },
                {
                    "rule_id": "rule_standard",
                    "priority_order": 2,
                    "when_complexity": ["standard"],
                    "target_slots": ["slot_cloud_backup", "slot_local_medium"],
                },
            ],
        )

        # 1. Privacy tier local_only filters out cloud slots cleanly.
        priv = select_route(
            models=models,
            router=router,
            goal={
                "complexity": "standard",
                "data_privacy_tier": "local_only",
                "required_capabilities": ["code_generation"],
            },
        )
        self.assertEqual(priv["selected_model_id"], "slot_local_medium")
        self.assertIn("slot_cloud_primary", priv["rejected_candidates"])
        self.assertIn("slot_cloud_backup", priv["rejected_candidates"])

        # 2. High-stakes rule selects primary slot when healthy, walks fallback_chain when limited.
        healthy_usage = {
            "snapshot_at_utc": "2026-12-06T12:00:00Z",
            "scope": "workspace",
            "remaining_budget_usd": 40.0,
            "period_budget_usd": 50.0,
            "quota_headroom_ratio": 0.8,
            "models": [
                {"model_id": "slot_cloud_primary", "health_status": "healthy", "remaining_rpm": 20},
                {"model_id": "slot_cloud_backup", "health_status": "healthy", "remaining_rpm": 50},
            ],
        }
        primary = select_route(
            models=models,
            router=router,
            goal={
                "complexity": "high_stakes",
                "task_priority": "critical",
                "required_capabilities": ["extended_reasoning"],
            },
            usage_snapshot=healthy_usage,
        )
        self.assertEqual(primary["selected_model_id"], "slot_cloud_primary")
        self.assertEqual(primary["matched_rule_id"], "rule_high_stakes")

        rate_limited_usage = {
            **healthy_usage,
            "models": [
                {
                    "model_id": "slot_cloud_primary",
                    "health_status": "rate_limited",
                    "cooldown_until_utc": "2026-12-06T12:05:00Z",
                    "remaining_rpm": 0,
                },
                {"model_id": "slot_cloud_backup", "health_status": "healthy", "remaining_rpm": 50},
            ],
        }
        fallback = select_route(
            models=models,
            router=router,
            goal={
                "complexity": "high_stakes",
                "task_priority": "critical",
                "required_capabilities": ["extended_reasoning"],
            },
            usage_snapshot=rate_limited_usage,
        )
        self.assertEqual(fallback["selected_model_id"], "slot_cloud_backup")
        self.assertIn("slot_cloud_primary", fallback["rejected_candidates"])

        # 3. Quota degradation downgrades normal/low priority to local tier; high keeps cloud.
        low_headroom_usage = {
            "snapshot_at_utc": "2026-12-06T12:00:00Z",
            "scope": "workspace",
            "remaining_budget_usd": 5.0,
            "period_budget_usd": 50.0,
            "quota_headroom_ratio": 0.1,
            "models": [
                {"model_id": "slot_cloud_backup", "health_status": "healthy"},
                {"model_id": "slot_local_medium", "health_status": "healthy"},
            ],
        }
        downgraded = select_route(
            models=models,
            router=router,
            goal={
                "complexity": "standard",
                "task_priority": "normal",
                "required_capabilities": ["code_generation"],
            },
            usage_snapshot=low_headroom_usage,
        )
        self.assertTrue(downgraded["degraded_for_quota"])
        self.assertEqual(downgraded["selected_model_id"], "slot_local_medium")

        preserved_high = select_route(
            models=models,
            router=router,
            goal={
                "complexity": "standard",
                "task_priority": "high",
                "required_capabilities": ["code_generation"],
            },
            usage_snapshot=low_headroom_usage,
        )
        self.assertFalse(preserved_high["degraded_for_quota"])
        self.assertEqual(preserved_high["selected_model_id"], "slot_cloud_backup")

        # 4. Latency and cost bounds reject slow or expensive slots deterministically.
        fast_cheap = select_route(
            models=models,
            router=router,
            goal={
                "complexity": "standard",
                "max_latency_ms": 1500,
                "max_cost_usd": 0.0,
                "required_capabilities": ["code_generation"],
            },
        )
        self.assertEqual(fast_cheap["selected_model_id"], "slot_local_medium")
        self.assertIn("slot_cloud_primary", fast_cheap["rejected_candidates"])
        self.assertIn("slot_cloud_backup", fast_cheap["rejected_candidates"])

    def test_context_tier_bounds_tie_breakers_and_live_catalog_safe_fallback(self) -> None:
        """Context tier escalates with tokens, tie-breakers work, and planned models stay gated."""
        router = _synthetic_router(
            "tie_router",
            router_type="coordination_proxy",
            confidence_threshold=0.5,
            tie_breaker_rule="lowest_cost",
        )
        self.assertEqual(resolve_context_tier(router, estimated_input_tokens=500), "small")
        self.assertEqual(resolve_context_tier(router, estimated_input_tokens=10000), "medium")
        self.assertEqual(resolve_context_tier(router, estimated_input_tokens=50000), "large")
        self.assertEqual(resolve_context_tier(router, estimated_input_tokens=150000), "extended")
        self.assertEqual(
            resolve_context_tier(
                router,
                {"complexity": "standard", "context_tier_hint": "large"},
                estimated_input_tokens=500,
            ),
            "large",
        )

        # Identical score models break ties via escalate_human cleanly.
        m1 = _synthetic_model("slot_a", tier="local", privacy_tier="local_only")
        m2 = _synthetic_model("slot_b", tier="local", privacy_tier="local_only")
        esc_router = _synthetic_router(
            "esc_router",
            router_type="council_reducer",
            confidence_threshold=0.5,
            tie_breaker_rule="escalate_human",
        )
        tied = select_route(models=[m1, m2], router=esc_router, goal={"complexity": "standard"})
        self.assertTrue(tied["escalate_tie"])
        self.assertIsNone(tied["selected_model_id"])
        self.assertEqual(tied["selected_target"], "synthetic_fallback")

        # Planned-only catalogs stay gated in active-only mode and fall back safely.
        planned_only_router = _synthetic_router("planned_gate_router")
        planned_model = _synthetic_model("planned_only_slot", status="planned")
        gated_decision = select_route(
            models=[planned_model],
            router=planned_only_router,
            goal={"complexity": "standard", "task_priority": "normal"},
            allowed_model_statuses=("active",),
        )
        self.assertIsNone(gated_decision["selected_model_id"])
        self.assertEqual(gated_decision["selected_target"], "synthetic_fallback")

        # Live catalogs/models.json routes cleanly in active-only mode (active slot or fallback).
        live_decision, live_err = route_from_catalogs(
            goal={"complexity": "standard", "task_priority": "normal"},
            allowed_model_statuses=("active",),
        )
        self.assertIsNone(live_err)
        assert live_decision is not None
        live_models, live_models_err = load_models_catalog()
        self.assertEqual(live_models_err, [])
        active_live_ids = {
            str(m["model_id"]) for m in live_models if str(m.get("status")) == "active"
        }
        if active_live_ids:
            self.assertIn(live_decision["selected_model_id"], active_live_ids)
        else:
            self.assertIsNone(live_decision["selected_model_id"])
            self.assertEqual(live_decision["selected_target"], "init_handler")

        # Planning simulation across live catalogs selects deterministic rule slots cleanly.
        sim_decision, sim_err = route_from_catalogs(
            goal={
                "complexity": "minimal",
                "task_priority": "low",
                "context_tier_hint": "small",
            },
            allowed_model_statuses=("active", "planned"),
        )
        self.assertIsNone(sim_err)
        assert sim_decision is not None
        self.assertEqual(sim_decision["matched_rule_id"], "local_fast_minimal")
        self.assertEqual(sim_decision["selected_model_id"], "local_openai_compatible_workstation")


class TestShadowEvaluationAndTrajectoryIntegration(unittest.TestCase):
    """Verify counterfactual shadow evaluation and end-to-end RL trajectory schema compliance."""

    def test_shadow_evaluation_logs_counterfactuals_and_valid_trajectories(self) -> None:
        """Shadow router compares counterfactual selection and emits schema-valid trajectories."""
        traj_schema = load_schema(RL_TRAJECTORY_SCHEMA_PATH)
        models, m_err = load_models_catalog()
        routers, r_err = load_routers_catalog()
        self.assertEqual(m_err, [])
        self.assertEqual(r_err, [])

        primary_router, p_err = resolve_router_entry(routers, "deterministic_rule_router")
        bandit_router, b_err = resolve_router_entry(routers, "contextual_bandit_router")
        self.assertIsNone(p_err)
        self.assertIsNone(b_err)
        assert primary_router is not None
        assert bandit_router is not None

        decision = select_route(
            models=models,
            router=primary_router,
            shadow_router=bandit_router,
            goal={
                "complexity": "standard",
                "task_priority": "normal",
                "context_tier_hint": "medium",
            },
            allowed_model_statuses=("active", "planned"),
        )
        self.assertEqual(decision["selected_model_id"], "local_ollama_qwen3_8_27b")
        shadow = decision["shadow_evaluation"]
        assert shadow is not None
        self.assertEqual(shadow["shadow_router_id"], "contextual_bandit_router")
        candidates = shadow["candidates_considered"]
        self.assertTrue(candidates)
        dynamic_floor = 1.0 / (len(candidates) * 2)
        self.assertGreater(shadow["propensity_score"], 0.0)
        self.assertGreaterEqual(shadow["propensity_score"], dynamic_floor)
        self.assertLessEqual(shadow["propensity_score"], 1.0)

        # Direct evaluate_shadow_routing without alternate router uses RL-prior shadow scorer.
        direct_shadow = evaluate_shadow_routing(
            primary_router=primary_router,
            primary_selected_model_id=decision["selected_model_id"],
            primary_selected_score=decision["selected_score"],
            models=models,
            goal={"complexity": "standard", "context_tier_hint": "medium"},
            allowed_model_statuses=("active", "planned"),
        )
        self.assertEqual(
            direct_shadow["shadow_router_id"],
            "deterministic_rule_router:shadow_rl_prior",
        )
        self.assertIn("agreed", direct_shadow)

        # End-to-end run_loop emits schema-valid rl_trajectory_record with shadow_evaluation.
        telemetry_events: list[dict[str, Any]] = []
        usage = {
            "snapshot_at_utc": "2026-12-06T12:00:00Z",
            "scope": "workspace",
            "remaining_budget_usd": 40.0,
            "period_budget_usd": 50.0,
            "quota_headroom_ratio": 0.8,
            "models": [
                {"model_id": "local_ollama_qwen3_8_27b", "health_status": "healthy"},
                {"model_id": "coordination_routed_default", "health_status": "healthy"},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = Path(tmp_dir) / "current.json"
            loop_res = run_loop(
                ledger_path=ledger,
                skill_names=(),
                goal={
                    "complexity": "standard",
                    "task_priority": "normal",
                    "input_format_id": "minimal_ledger_slice",
                    "roadblock_persistence_mode": "ledger_embedded",
                },
                usage_snapshot=usage,
                shadow_router_id="contextual_bandit_router",
                telemetry_callback=lambda ev: telemetry_events.append(dict(ev)),
            )

        active_live_ids = {str(m["model_id"]) for m in models if str(m.get("status")) == "active"}
        self.assertEqual(loop_res["status"], "completed")
        self.assertGreaterEqual(len(telemetry_events), 1)
        for event in telemetry_events:
            self.assertEqual(validate_payload(event, traj_schema), [])
            self.assertEqual(event["input_format_id"], "minimal_ledger_slice")
            self.assertEqual(event["roadblock_persistence_mode"], "ledger_embedded")
            if active_live_ids:
                self.assertIn(event["selected_model_id"], active_live_ids)
            else:
                self.assertIsNone(event["selected_model_id"])
            self.assertIsInstance(event.get("shadow_evaluation"), dict)
            self.assertEqual(
                event["shadow_evaluation"]["shadow_router_id"],
                "contextual_bandit_router",
            )


if __name__ == "__main__":
    unittest.main()
