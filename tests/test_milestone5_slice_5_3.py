"""Unit tests for Milestone 5 Slice 5.3 harness loop hardening and roadblock-to-gate loop."""

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from mprovenAI.harness.harness import (
    build_execution_sequence,
    compute_step_reward,
    load_state,
    resolve_effective_max_iterations,
    resolve_harness_profile,
    run_loop,
    run_step,
)
from mprovenAI.harness.runtime_policy import (
    RL_TRAJECTORY_SCHEMA_PATH,
    ROADBLOCK_SCHEMA_PATH,
    build_roadblock_record,
    evaluate_approval_policy,
    record_roadblock_in_ledger,
)
from mprovenAI.harness.validate import (
    LEDGER_SCHEMA_PATH,
    build_step_decision,
    load_schema,
    validate_payload,
)


def _custom_profile(**overrides: Any) -> dict[str, Any]:
    """Construct a schema-valid harness profile dictionary with optional overrides."""
    base: dict[str, Any] = {
        "harness_id": "custom_runner",
        "harness_type": "custom",
        "max_iterations": 6,
        "max_tool_calls_per_turn": 4,
        "environment": "local",
        "network_access": "disabled",
        "filesystem_mount": "workspace_rw",
        "stop_conditions": [
            "ledger_phase_complete",
            "deterministic_gate_blocked",
            "human_approval_required",
            "max_iterations_reached",
        ],
        "loop_detection_threshold": 3,
        "max_wall_clock_seconds": 60,
        "human_approval_gate": False,
        "execution_stages": [
            "load_state",
            "project_context",
            "pre_call_gates",
            "invoke_handler",
            "post_call_gates",
            "commit_state",
        ],
        "status": "active",
    }
    base.update(overrides)
    return base


class TestDynamicCatalogGatesAndFailures(unittest.TestCase):
    """Verify dynamic pre_call/post_call catalog gate and failure safeguard execution."""

    def test_promoted_regex_and_schema_gates_enforce_with_zero_python_edits(self) -> None:
        """Promoted pre_call/post_call rules respect applies_to_harnesses and blocking flag."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            strict_schema = root / "strict_delta.json"
            strict_schema.write_text(
                json.dumps(
                    {
                        "$schema": "https://json-schema.org/draft/2020-12/schema",
                        "type": "object",
                        "required": [
                            "phase_delta",
                            "artifacts_added",
                            "handoff_summary",
                            "next_step",
                        ],
                        "properties": {
                            "phase_delta": {"type": "string", "minLength": 1},
                            "artifacts_added": {"type": "array", "items": {"type": "string"}},
                            "handoff_summary": {"type": "string", "minLength": 1},
                            "next_step": {"type": "string", "minLength": 1},
                        },
                    }
                ),
                encoding="utf-8",
            )
            gates_path = root / "gates.json"
            gates_path.write_text(
                json.dumps(
                    {
                        "gates": [
                            {
                                "check_id": "promoted_pre_regex",
                                "gate_type": "regex_exclusion",
                                "execution_phase": "pre_call",
                                "blocking": True,
                                "target_scope": ["projected_context"],
                                "command_template": "python -m mprovenAI.harness.run_gates",
                                "on_fail_action": "block_step",
                                "max_gate_retries": 0,
                                "patterns": [r"BLOCK_TOKEN"],
                                "rl_penalty_weight": -0.8,
                                "applies_to_harnesses": ["dev"],
                                "status": "active",
                            },
                            {
                                "check_id": "prod_only_post_regex",
                                "gate_type": "regex_exclusion",
                                "execution_phase": "post_call",
                                "blocking": True,
                                "target_scope": ["step_decision"],
                                "command_template": "python -m mprovenAI.harness.run_gates",
                                "on_fail_action": "block_step",
                                "max_gate_retries": 0,
                                "patterns": [r"PROD_FORBIDDEN_MARKER"],
                                "rl_penalty_weight": -1.2,
                                "applies_to_harnesses": ["prod"],
                                "status": "active",
                            },
                            {
                                "check_id": "promoted_post_schema",
                                "gate_type": "schema_validation",
                                "execution_phase": "post_call",
                                "blocking": True,
                                "target_scope": ["step_decision"],
                                "command_template": "python -m mprovenAI.harness.run_gates",
                                "on_fail_action": "block_step",
                                "max_gate_retries": 0,
                                "schema_ref": str(strict_schema),
                                "rl_penalty_weight": -0.6,
                                "applies_to_harnesses": ["dev"],
                                "status": "active",
                            },
                            {
                                "check_id": "advisory_post_warning",
                                "gate_type": "regex_exclusion",
                                "execution_phase": "post_call",
                                "blocking": False,
                                "target_scope": ["step_decision"],
                                "command_template": "python -m mprovenAI.harness.run_gates",
                                "on_fail_action": "report_warning",
                                "max_gate_retries": 0,
                                "patterns": [r"SOFT_ADVISORY"],
                                "applies_to_harnesses": ["all"],
                                "status": "active",
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            failures_path = root / "failures.json"
            failures_path.write_text(json.dumps({"failures": []}), encoding="utf-8")

            # Pre-call promoted regex blocks dev step.
            pre_blocked = run_step(
                step_name="BLOCK_TOKEN_step",
                ledger_path=root / "l1.json",
                skill_names=(),
                gates_catalog_path=gates_path,
                failures_catalog_path=failures_path,
            )
            self.assertEqual(pre_blocked["status"], "blocked")
            self.assertIn("promoted_pre_regex", pre_blocked["reason"])
            self.assertFalse((root / "l1.json").exists())

            # Post-call promoted schema blocks dev when next_step is absent.
            post_schema_blocked = run_step(
                step_name="init",
                ledger_path=root / "l2.json",
                skill_names=(),
                gates_catalog_path=gates_path,
                failures_catalog_path=failures_path,
                handler=lambda _slice: build_step_decision(
                    phase_delta="INIT_COMPLETE",
                    handoff_summary="Outcome: valid base schema without next_step.",
                ),
            )
            self.assertEqual(post_schema_blocked["status"], "blocked")
            self.assertIn("promoted_post_schema", post_schema_blocked["reason"])

            # prod_only_post_regex does not block dev; advisory_post_warning records warning only.
            dev_ok = run_step(
                step_name="init",
                ledger_path=root / "l3.json",
                skill_names=(),
                gates_catalog_path=gates_path,
                failures_catalog_path=failures_path,
                handler=lambda _slice: build_step_decision(
                    phase_delta="INIT_COMPLETE",
                    handoff_summary="Outcome: PROD_FORBIDDEN_MARKER and SOFT_ADVISORY verified.",
                    next_step="verify",
                ),
            )
            self.assertEqual(dev_ok["status"], "committed")
            self.assertTrue(dev_ok.get("gate_warnings"))
            self.assertIn("advisory_post_warning", dev_ok["gate_warnings"][0])

            # prod_only_post_regex blocks prod when matched.
            prod_blocked = run_step(
                step_name="init",
                ledger_path=root / "l4.json",
                harness_id="prod",
                skill_names=(),
                gates_catalog_path=gates_path,
                failures_catalog_path=failures_path,
                approval_callback=lambda _payload: True,
                handler=lambda _slice: build_step_decision(
                    phase_delta="INIT_COMPLETE",
                    handoff_summary="Outcome: PROD_FORBIDDEN_MARKER triggered.",
                ),
            )
            self.assertEqual(prod_blocked["status"], "blocked")
            self.assertIn("prod_only_post_regex", prod_blocked["reason"])

    def test_failure_safeguards_and_corrupt_catalogs_fail_closed(self) -> None:
        """Active failures.json rules enforce dynamically and missing catalogs fail closed."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            gates_path = root / "gates.json"
            gates_path.write_text(json.dumps({"gates": []}), encoding="utf-8")
            failures_path = root / "failures.json"
            failures_path.write_text(
                json.dumps(
                    {
                        "failures": [
                            {
                                "failure_id": "custom_leak_pattern",
                                "trigger_condition": "Candidate output contains custom marker.",
                                "recovery_action": "block_step",
                                "severity": "high",
                                "status": "active",
                                "rl_penalty": -1.5,
                                "check_type": "regex_exclusion",
                                "patterns": [r"LEAK_SENTINEL"],
                                "retryable": False,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            blocked = run_step(
                step_name="init",
                ledger_path=root / "l1.json",
                skill_names=(),
                gates_catalog_path=gates_path,
                failures_catalog_path=failures_path,
                handler=lambda _slice: build_step_decision(
                    phase_delta="INIT_COMPLETE",
                    handoff_summary="Outcome: LEAK_SENTINEL detected.",
                ),
            )
            self.assertEqual(blocked["status"], "blocked")
            self.assertIn("custom_leak_pattern", blocked["failure_ids"])

            # Missing gates catalog fails closed cleanly.
            missing_gates = run_step(
                step_name="init",
                ledger_path=root / "l2.json",
                skill_names=(),
                gates_catalog_path=root / "absent_gates.json",
            )
            self.assertEqual(missing_gates["status"], "blocked")
            self.assertIn("pre-call catalog load failed", missing_gates["reason"])

            # Missing resilience catalog fails closed cleanly.
            missing_res = run_step(
                step_name="init",
                ledger_path=root / "l3.json",
                skill_names=(),
                resilience_catalog_path=root / "absent_resilience.json",
            )
            self.assertEqual(missing_res["status"], "blocked")
            self.assertIn("resilience catalog failed", missing_res["reason"])


class TestRoadblockCaptureDeduplicationAndBounding(unittest.TestCase):
    """Verify schema-valid roadblock capture, secret redaction, deduplication, and bounding."""

    def test_roadblock_capture_on_gate_block_adversarial_and_human_rejection(self) -> None:
        """Blocked outcomes emit schema-valid roadblocks via callback and preserve disk Ledger."""
        rb_schema = load_schema(ROADBLOCK_SCHEMA_PATH)
        captured: list[dict[str, Any]] = []

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            ledger = root / "current.json"

            # 1. Pre-call gate block captures roadblock and redacts secrets.
            fake_secret = "".join(["AKIA", "0123456789ABCDEF"])
            pre_res = run_step(
                step_name=f"do not leak {fake_secret}",
                ledger_path=ledger,
                skill_names=(),
                roadblock_callback=lambda rec: captured.append(dict(rec)),
            )
            self.assertEqual(pre_res["status"], "blocked")
            self.assertFalse(ledger.exists())
            self.assertEqual(len(captured), 1)
            self.assertEqual(validate_payload(captured[0], rb_schema), [])
            self.assertEqual(captured[0]["source"], "pre_call_gate")
            self.assertNotIn(fake_secret, captured[0]["disagreement_summary"])

            # 2. Adversarial disagreement captures roadblock.
            adv_res = run_step(
                step_name="init",
                ledger_path=ledger,
                goal={"complexity": "high_stakes"},
                adversarial_reviewer=lambda _ctx: {
                    "approved": False,
                    "reason": "unresolved boundary conflict",
                },
                approval_callback=lambda _payload: True,
                roadblock_callback=lambda rec: captured.append(dict(rec)),
            )
            self.assertEqual(adv_res["status"], "blocked")
            self.assertFalse(ledger.exists())
            self.assertEqual(captured[-1]["source"], "adversarial_review")
            self.assertEqual(validate_payload(captured[-1], rb_schema), [])

            # 3. Human approval decline captures roadblock.
            human_res = run_step(
                step_name="init",
                ledger_path=ledger,
                harness_id="prod",
                approval_callback=lambda _payload: False,
                roadblock_callback=lambda rec: captured.append(dict(rec)),
            )
            self.assertEqual(human_res["status"], "blocked")
            self.assertFalse(ledger.exists())
            self.assertEqual(captured[-1]["source"], "human_rejection")
            self.assertEqual(validate_payload(captured[-1], rb_schema), [])

    def test_record_roadblock_in_ledger_deduplicates_and_bounds_compact_summaries(self) -> None:
        """ledger['roadblocks'] deduplicates matching roadblock_id entries and enforces cap."""
        ledger_schema = load_schema(LEDGER_SCHEMA_PATH)
        state: dict[str, Any] = {
            "phase": "INIT",
            "open_questions": [],
            "artifacts": [],
            "attempt_counts": {"init": 1},
            "audit_log": [],
        }
        rb_a = build_roadblock_record(
            source="post_call_gate",
            harness_id="dev",
            step_name="init",
            stage="post_call_gates",
            summary="Extra field detected on step decision.",
            gate_id="structural_validator",
            failure_id="schema_extra_field",
        )
        rb_a_dup = build_roadblock_record(
            source="post_call_gate",
            harness_id="dev",
            step_name="init",
            stage="post_call_gates",
            summary="Extra field detected on step decision.",
            gate_id="structural_validator",
            failure_id="schema_extra_field",
            occurrence_count=2,
        )
        self.assertEqual(rb_a["roadblock_id"], rb_a_dup["roadblock_id"])

        updated = record_roadblock_in_ledger(state, rb_a, max_entries=3)
        updated = record_roadblock_in_ledger(updated, rb_a_dup, max_entries=3)
        self.assertEqual(len(updated["roadblocks"]), 1)

        for idx in range(4):
            rb_extra = build_roadblock_record(
                source="post_call_gate",
                harness_id="dev",
                step_name=f"step_{idx}",
                stage="post_call_gates",
                summary=f"Distinct issue number {idx}.",
            )
            updated = record_roadblock_in_ledger(updated, rb_extra, max_entries=3)

        self.assertEqual(len(updated["roadblocks"]), 3)
        self.assertEqual(validate_payload(updated, ledger_schema), [])
        self.assertEqual(
            [item["summary"] for item in updated["roadblocks"]],
            [
                "Distinct issue number 1.",
                "Distinct issue number 2.",
                "Distinct issue number 3.",
            ],
        )

    def test_delta_disagreement_flags_persist_compact_roadblocks_on_commit(self) -> None:
        """Passing delta with disagreement_flags records schema-valid ledger['roadblocks']."""
        ledger_schema = load_schema(LEDGER_SCHEMA_PATH)
        captured: list[dict[str, Any]] = []

        def flagging_handler(_slice: dict[str, Any]) -> dict[str, Any]:
            return {
                "phase_delta": "INIT_COMPLETE",
                "artifacts_added": [],
                "handoff_summary": "Outcome: surfaced schema ambiguity for triage.",
                "disagreement_flags": [
                    {
                        "source": "adversarial_review",
                        "summary": "Review quota degradation fallback on empty local pool.",
                        "severity": "medium",
                        "requires_ratchet": True,
                    }
                ],
            }

        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = Path(tmp_dir) / "current.json"
            result = run_step(
                ledger_path=ledger,
                handler=flagging_handler,
                roadblock_callback=lambda rec: captured.append(dict(rec)),
            )
            self.assertEqual(result["status"], "committed")
            self.assertEqual(len(captured), 1)
            disk_state = load_state(ledger)
            self.assertEqual(validate_payload(disk_state, ledger_schema), [])
            self.assertEqual(len(disk_state["roadblocks"]), 1)
            self.assertEqual(
                disk_state["roadblocks"][0]["roadblock_id"], captured[0]["roadblock_id"]
            )


class TestDeclarativeApprovalAndLoopHardening(unittest.TestCase):
    """Verify declarative approval_policy, fail-closed adaptive policy, scaling, attempts, steps."""

    def test_approval_policy_evaluates_declaratively_across_all_modes(self) -> None:
        """Arbitrary harness IDs evaluate none, on_mutation, on_high_stakes, always, and unknown."""
        none_profile = _custom_profile(
            approval_policy={
                "mode": "none",
                "trigger_conditions": ["schema_change"],
                "approver_role": "developer",
            }
        )
        self.assertFalse(
            evaluate_approval_policy(none_profile, {"complexity": "high_stakes"})["required"]
        )
        self.assertTrue(
            evaluate_approval_policy(
                none_profile, {"complexity": "standard", "require_human_approval": True}
            )["required"]
        )

        mutation_profile = _custom_profile(
            approval_policy={
                "mode": "on_mutation",
                "trigger_conditions": ["schema_change", "catalog_mutation"],
                "approver_role": "developer",
            }
        )
        self.assertFalse(
            evaluate_approval_policy(mutation_profile, {"complexity": "standard"})["required"]
        )
        matched = evaluate_approval_policy(
            mutation_profile,
            {"complexity": "standard", "mutation_triggers": ["catalog_mutation"]},
        )
        self.assertTrue(matched["required"])
        self.assertEqual(matched["matched_triggers"], ["catalog_mutation"])
        self.assertEqual(matched["approver_role"], "developer")

        high_stakes_profile = _custom_profile(
            approval_policy={
                "mode": "on_high_stakes",
                "trigger_conditions": ["protected_path_change"],
                "approver_role": "code_owner",
            }
        )
        self.assertFalse(
            evaluate_approval_policy(high_stakes_profile, {"complexity": "standard"})["required"]
        )
        self.assertTrue(
            evaluate_approval_policy(high_stakes_profile, {"complexity": "high_stakes"})["required"]
        )
        self.assertTrue(
            evaluate_approval_policy(
                high_stakes_profile,
                {"complexity": "standard", "mutation_triggers": ["protected_path_change"]},
            )["required"]
        )

        always_profile = _custom_profile(
            approval_policy={
                "mode": "always",
                "trigger_conditions": ["state_commit"],
                "approver_role": "end_user",
            }
        )
        always_seq, err = build_execution_sequence(always_profile)
        self.assertIsNone(err)
        self.assertIn("human_approval_gate", always_seq)

        unknown_profile = _custom_profile(
            approval_policy={
                "mode": "unexpected_mode",
                "trigger_conditions": [],
                "approver_role": "developer",
            }
        )
        self.assertTrue(evaluate_approval_policy(unknown_profile)["required"])

    def test_dev_mutation_trigger_inserts_approval_gate_and_passes_policy_context(self) -> None:
        """Dev profile activates human_approval_gate on schema_change mutation trigger."""
        seen_payloads: list[dict[str, Any]] = []
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = Path(tmp_dir) / "current.json"
            blocked = run_step(
                ledger_path=ledger,
                harness_id="dev",
                goal={"complexity": "standard", "mutation_triggers": ["schema_change"]},
            )
            self.assertEqual(blocked["status"], "blocked")
            self.assertIn("human_approval_required", blocked["reason"])

            def approve_and_capture(payload: Any) -> bool:
                seen_payloads.append(dict(payload))
                return True

            approved = run_step(
                ledger_path=ledger,
                harness_id="dev",
                goal={"complexity": "standard", "mutation_triggers": ["schema_change"]},
                approval_callback=approve_and_capture,
            )
            self.assertEqual(approved["status"], "committed")
            self.assertEqual(seen_payloads[0]["approver_role"], "developer")
            self.assertEqual(seen_payloads[0]["matched_triggers"], ["schema_change"])

    def test_omitted_adaptive_loop_policy_fails_closed_and_honors_iteration_scaling(self) -> None:
        """Profiles omitting adaptive_loop_policy disable expansion, contraction, and scaling."""
        profile_without_policy = _custom_profile(max_iterations=6)
        seq_high, err_high = build_execution_sequence(
            profile_without_policy,
            goal={
                "complexity": "high_stakes",
                "require_adversarial_review": True,
                "require_gate_ratchet": True,
                "record_trajectory": True,
            },
        )
        self.assertIsNone(err_high)
        self.assertNotIn("adversarial_review", seq_high)
        self.assertNotIn("gate_ratchet_review", seq_high)
        self.assertNotIn("emit_telemetry", seq_high)

        seq_ro, err_ro = build_execution_sequence(
            profile_without_policy,
            goal={"complexity": "minimal", "read_only": True},
        )
        self.assertIsNone(err_ro)
        self.assertIn("commit_state", seq_ro)

        # Scaling disabled when adaptive_loop_policy is omitted or allow_iteration_scaling is False.
        self.assertEqual(
            resolve_effective_max_iterations(
                profile_without_policy,
                goal={"complexity": "high_stakes", "max_iterations_override": 20},
            ),
            6,
        )
        prod_profile, _ = resolve_harness_profile("prod")
        assert prod_profile is not None
        self.assertEqual(
            resolve_effective_max_iterations(
                prod_profile, goal={"complexity": "high_stakes", "max_iterations_override": 20}
            ),
            prod_profile["max_iterations"],
        )
        self.assertEqual(
            resolve_effective_max_iterations(prod_profile, goal={"complexity": "minimal"}),
            prod_profile["max_iterations"],
        )

    def test_attempt_counts_update_durably_and_run_loop_follows_next_step(self) -> None:
        """run_loop advances step_name via delta['next_step'] and persists attempt_counts."""
        observed_phases: list[str] = []

        def multi_step_handler(ledger_slice: dict[str, Any]) -> dict[str, Any]:
            phase = str(ledger_slice.get("phase", "INIT"))
            observed_phases.append(phase)
            if phase == "INIT":
                return build_step_decision(
                    phase_delta="VERIFIED",
                    handoff_summary="Outcome: initialized and routed to verify.",
                    next_step="verify",
                )
            if phase == "VERIFIED":
                return build_step_decision(
                    phase_delta="COMPLETE",
                    handoff_summary="Outcome: verified and completed cleanly.",
                )
            return build_step_decision(
                phase_delta="COMPLETE",
                handoff_summary="Outcome: already complete.",
            )

        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger = Path(tmp_dir) / "current.json"
            outcome = run_loop(
                step_name="init",
                ledger_path=ledger,
                skill_names=(),
                handler=multi_step_handler,
            )
            self.assertEqual(outcome["status"], "completed")
            self.assertEqual(outcome["iterations"], 2)
            self.assertEqual(
                [item["step_name"] for item in outcome["trajectory"]],
                ["init", "verify"],
            )
            persisted = load_state(ledger)
            self.assertEqual(persisted["attempt_counts"], {"init": 1, "verify": 1})
            self.assertEqual(observed_phases, ["INIT", "VERIFIED"])


class TestResilienceRetriesCircuitBreakerAndWeightedTelemetry(unittest.TestCase):
    """Verify bounded resilience retries, circuit breaking, and catalog-weighted trajectories."""

    def test_resilience_retry_injects_error_trace_recovers_and_persists_roadblock(self) -> None:
        """Bounded retry recovers from schema_extra_field, increments attempts, and logs reward."""
        rb_schema = load_schema(ROADBLOCK_SCHEMA_PATH)
        traj_schema = load_schema(RL_TRAJECTORY_SCHEMA_PATH)
        roadblocks_seen: list[dict[str, Any]] = []
        telemetry_seen: list[dict[str, Any]] = []
        received_slices: list[dict[str, Any]] = []

        def flaky_handler(ledger_slice: dict[str, Any]) -> dict[str, Any]:
            received_slices.append(dict(ledger_slice))
            if len(received_slices) == 1:
                return {
                    "phase_delta": "INIT_COMPLETE",
                    "artifacts_added": [],
                    "handoff_summary": "Outcome: first attempt with undeclared key.",
                    "unexpected_field": True,
                }
            return build_step_decision(
                phase_delta="INIT_COMPLETE",
                handoff_summary="Outcome: recovered cleanly on retry attempt.",
            )

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            resilience_path = root / "resilience.json"
            resilience_path.write_text(
                json.dumps(
                    {
                        "resilience": [
                            {
                                "policy_id": "schema_validation_retry",
                                "retry_triggers": ["schema_extra_field", "missing_handoff"],
                                "escalation_sequence": ["inject_schema_error_and_retry"],
                                "max_retries": 2,
                                "backoff_strategy": "exponential",
                                "base_delay_ms": 100,
                                "circuit_breaker_threshold": 3,
                                "idempotency_required": True,
                                "rl_reward_penalty": -0.3,
                                "inject_error_trace": True,
                                "expand_context_on_retry": True,
                                "temperature_bump": 0.0,
                                "retry_input_format_id": "expanded_retry_slice",
                                "emit_roadblock_on_trip": True,
                                "status": "active",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            ledger = root / "current.json"
            result = run_step(
                ledger_path=ledger,
                skill_names=(),
                handler=flaky_handler,
                resilience_catalog_path=resilience_path,
                roadblock_callback=lambda rec: roadblocks_seen.append(dict(rec)),
                telemetry_callback=lambda ev: telemetry_seen.append(dict(ev)),
            )

            self.assertEqual(result["status"], "committed")
            self.assertEqual(result["attempts"], 2)
            self.assertEqual(result["backoff_schedule_ms"], [100])
            self.assertEqual(len(received_slices), 2)
            self.assertIn("retry_context", received_slices[1])
            self.assertEqual(received_slices[1]["retry_context"]["attempt"], 2)
            self.assertEqual(
                received_slices[1]["retry_context"]["input_format_id"],
                "expanded_retry_slice",
            )
            # Expanded retry slice projects additional whitelisted Ledger fields.
            self.assertIn("attempt_counts", received_slices[1])

            persisted = load_state(ledger)
            self.assertEqual(persisted["attempt_counts"], {"init": 2})
            self.assertEqual(len(persisted["roadblocks"]), 1)
            self.assertEqual(len(roadblocks_seen), 1)
            self.assertEqual(validate_payload(roadblocks_seen[0], rb_schema), [])
            self.assertEqual(len(telemetry_seen), 1)
            self.assertEqual(validate_payload(telemetry_seen[0], traj_schema), [])
            # Retry recovery carries lower reward than clean first-try commit.
            dev_profile, _ = resolve_harness_profile("dev")
            assert dev_profile is not None
            self.assertLess(
                result["reward_signal"],
                compute_step_reward(dev_profile, "committed"),
            )

    def test_circuit_breaker_trips_halts_retries_and_emits_escalation_roadblock(self) -> None:
        """Consecutive failures trip circuit breaker, halt retries, and preserve disk Ledger."""
        rb_schema = load_schema(ROADBLOCK_SCHEMA_PATH)
        traj_schema = load_schema(RL_TRAJECTORY_SCHEMA_PATH)
        roadblocks_seen: list[dict[str, Any]] = []
        telemetry_seen: list[dict[str, Any]] = []
        calls = {"count": 0}

        def always_invalid(_slice: dict[str, Any]) -> dict[str, Any]:
            calls["count"] += 1
            return {
                "phase_delta": "INIT_COMPLETE",
                "artifacts_added": [],
                "handoff_summary": "Outcome: invalid extra key every time.",
                "extra_bad_field": calls["count"],
            }

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            resilience_path = root / "resilience.json"
            resilience_path.write_text(
                json.dumps(
                    {
                        "resilience": [
                            {
                                "policy_id": "schema_validation_retry",
                                "retry_triggers": ["schema_extra_field"],
                                "escalation_sequence": [
                                    "inject_schema_error_and_retry",
                                    "escalate_human",
                                ],
                                "max_retries": 4,
                                "backoff_strategy": "fixed",
                                "base_delay_ms": 50,
                                "circuit_breaker_threshold": 2,
                                "idempotency_required": True,
                                "rl_reward_penalty": -0.3,
                                "inject_error_trace": True,
                                "expand_context_on_retry": False,
                                "temperature_bump": 0.0,
                                "retry_input_format_id": "expanded_retry_slice",
                                "emit_roadblock_on_trip": True,
                                "status": "active",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            ledger = root / "current.json"
            outcome = run_loop(
                ledger_path=ledger,
                skill_names=(),
                handler=always_invalid,
                resilience_catalog_path=resilience_path,
                roadblock_callback=lambda rec: roadblocks_seen.append(dict(rec)),
                telemetry_callback=lambda ev: telemetry_seen.append(dict(ev)),
            )

            self.assertEqual(outcome["status"], "blocked")
            self.assertEqual(outcome["stop_reason"], "circuit_breaker_tripped")
            self.assertEqual(calls["count"], 2)
            self.assertFalse(ledger.exists())
            self.assertTrue(outcome["last_result"].get("circuit_breaker_tripped"))
            sources = [rec["source"] for rec in roadblocks_seen]
            self.assertIn("post_call_gate", sources)
            self.assertIn("resilience_escalation", sources)
            for rec in roadblocks_seen:
                self.assertEqual(validate_payload(rec, rb_schema), [])
            self.assertEqual(len(telemetry_seen), 1)
            self.assertEqual(telemetry_seen[0]["status"], "blocked")
            self.assertEqual(validate_payload(telemetry_seen[0], traj_schema), [])

    def test_blocked_trajectories_emit_and_catalog_weights_differentiate_rewards(self) -> None:
        """Blocked runs emit valid trajectories with rewards weighted by gate/failure catalogs."""
        traj_schema = load_schema(RL_TRAJECTORY_SCHEMA_PATH)
        events: list[dict[str, Any]] = []

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            mild_block = run_step(
                step_name="do not proceed",
                ledger_path=root / "mild.json",
                skill_names=(),
                telemetry_callback=lambda ev: events.append(dict(ev)),
            )
            severe_block = run_step(
                step_name="conversation history leak",
                ledger_path=root / "severe.json",
                skill_names=(),
                telemetry_callback=lambda ev: events.append(dict(ev)),
            )

        self.assertEqual(mild_block["status"], "blocked")
        self.assertEqual(severe_block["status"], "blocked")
        self.assertEqual(len(events), 2)
        for ev in events:
            self.assertEqual(ev["status"], "blocked")
            self.assertEqual(validate_payload(ev, traj_schema), [])

        # Severe conversation_history (-1.5 - 1.5) scores lower than negative_framing (-0.5 - 0.5).
        self.assertLess(severe_block["reward_signal"], mild_block["reward_signal"])

        dev_profile, _ = resolve_harness_profile("dev")
        prod_profile, _ = resolve_harness_profile("prod")
        assert dev_profile is not None
        assert prod_profile is not None
        dev_weighted = compute_step_reward(
            dev_profile, "blocked", gate_penalties=[-1.0], failure_penalties=[-0.5]
        )
        prod_weighted = compute_step_reward(
            prod_profile, "blocked", gate_penalties=[-1.0], failure_penalties=[-0.5]
        )
        self.assertLess(prod_weighted, dev_weighted)

        models_schema = load_schema(Path("catalogs/schemas/models.json"))
        models_data = json.loads(Path("catalogs/models.json").read_text(encoding="utf-8"))
        self.assertEqual(validate_payload(models_data, models_schema), [])
        # Models schema supports both planned and active selectable entries cleanly.
        if models_data["models"]:
            activated_sample = {
                "models": [
                    {**models_data["models"][0], "status": "active"},
                    *models_data["models"][1:],
                ]
            }
            self.assertEqual(validate_payload(activated_sample, models_schema), [])


if __name__ == "__main__":
    unittest.main()
