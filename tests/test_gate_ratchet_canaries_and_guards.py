"""Unit tests for gate-ratchet canaries, shadow-mode rollout, and promotion guards."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from collections.abc import Mapping
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters.eval_parts.benchmarks.gate_ratchet_rollout import (
    GATE_RATCHET_LOG_ENV,
    evaluate_shadow_gate_rollout,
    format_gate_ratchet_rollout_report,
    resolve_gate_ratchet_log_path,
)
from adapters.eval_sweep import main as eval_sweep_main
from adapters.promote_parts.one_change import OneChangeExperimentConfig, run_one_change_experiment
from adapters.promote_parts.pr_boundary import PromotionRequest, promote_via_pr_boundary

from mprovenAI.harness.catalog_hygiene import load_roadmap_slices
from mprovenAI.harness.gate_ratchet_canaries import (
    build_shadow_evaluation_summary,
    evaluate_gate_ratchet_canaries,
    validate_gate_ratchet_canary_contract,
)
from mprovenAI.harness.gates import build_gate_ratchet_record, evaluate_gate_ratchet
from mprovenAI.harness.policy.post_call import evaluate_post_call_catalog_gates
from mprovenAI.harness.policy.pre_call import evaluate_pre_call_catalog_gates
from mprovenAI.harness.validate import load_schema, validate_payload


def _synth_regex_suite(
    *,
    max_fp: float = 0.0,
    max_fn: float = 0.0,
    max_golden_fp: float = 0.0,
) -> dict[str, Any]:
    return {
        "canary_id": "synth-regex-canary",
        "target_gate": "synth_raw_token_gate",
        "gate_type": "regex_exclusion",
        "status": "active",
        "description": "Synthetic pass/fail canary validating regex ratchet ceilings.",
        "candidate_gate": {
            "check_id": "synth_raw_token_gate",
            "gate_type": "regex_exclusion",
            "patterns": [r"\bsynth_forbidden_marker\b"],
        },
        "thresholds": {
            "max_false_positive_rate": max_fp,
            "max_false_negative_rate": max_fn,
            "max_golden_trajectory_false_positive_rate": max_golden_fp,
        },
        "pass_fixtures": [
            {
                "fixture_id": "synth-pass-01",
                "description": "Clean synthetic summary clears the candidate regex.",
                "text": "Synthetic microstep verified deterministic checks cleanly.",
            },
            {
                "fixture_id": "synth-pass-02",
                "description": "Second clean synthetic summary clears the candidate regex.",
                "text": "Ledger commit completed within budget bounds.",
            },
        ],
        "fail_fixtures": [
            {
                "fixture_id": "synth-fail-01",
                "description": "Synthetic marker triggers the candidate regex.",
                "text": "Output emitted synth_forbidden_marker inside payload.",
            },
            {
                "fixture_id": "synth-fail-02",
                "description": "Second synthetic marker triggers the candidate regex.",
                "text": "Trailing synth_forbidden_marker detected in handoff.",
            },
        ],
    }


def _synth_golden_traces() -> list[dict[str, Any]]:
    return [
        {
            "trajectory_id": "synth-golden-adv-01",
            "split": "dev",
            "reference_trace": {
                "final_state": "ADVANCED",
                "telemetry_summary": "Synthetic clean run passed verification with zero leaks.",
            },
        },
        {
            "trajectory_id": "synth-golden-blk-02",
            "split": "held_out",
            "reference_trace": {
                "final_state": "BLOCKED",
                "telemetry_summary": "Blocked run carrying synth_forbidden_marker stays excluded.",
            },
        },
    ]


class TestGateRatchetCanaryContractAndEvaluator(unittest.TestCase):
    """Verify canary fixture contracts, shadow-mode ceilings, and automatic hold behavior."""

    def test_canary_contract_rejects_missing_or_duplicate_fixtures_and_bad_rates(self) -> None:
        """Missing fixtures, duplicate IDs, missing payload/text, and invalid rates fail closed."""
        valid = _synth_regex_suite()
        self.assertEqual(validate_gate_ratchet_canary_contract(valid), [])
        self.assertTrue(validate_gate_ratchet_canary_contract("invalid"))

        bad_missing: dict[str, Any] = {"pass_fixtures": [], "fail_fixtures": []}
        errs = validate_gate_ratchet_canary_contract(bad_missing)
        self.assertTrue(any("pass_fixtures" in err for err in errs))
        self.assertTrue(any("fail_fixtures" in err for err in errs))

        bad_dup = {
            "pass_fixtures": [{"fixture_id": "synth-dup", "description": "Pass", "text": "ok"}],
            "fail_fixtures": [{"fixture_id": "synth-dup", "description": "Fail"}],
            "thresholds": {"max_false_positive_rate": 1.5, "max_false_negative_rate": -0.1},
        }
        dup_errs = validate_gate_ratchet_canary_contract(bad_dup)
        joined = " | ".join(dup_errs)
        self.assertIn("duplicate fixture_id", joined)
        self.assertIn("requires text and/or payload", joined)
        self.assertIn("max_false_positive_rate", joined)
        self.assertIn("max_false_negative_rate", joined)

    def test_clean_candidate_clears_shadow_canaries_and_golden_trajectories(self) -> None:
        """A well-calibrated regex candidate clears pass, fail, and golden traces cleanly."""
        suite = _synth_regex_suite()
        result = evaluate_gate_ratchet_canaries(
            suite["candidate_gate"],
            suite,
            golden_trajectories=_synth_golden_traces(),
        )
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["promotion_decision"], "promote")
        self.assertEqual(result["false_positive_rate"], 0.0)
        self.assertEqual(result["false_negative_rate"], 0.0)
        self.assertEqual(result["golden_trajectories_checked"], 1)
        self.assertEqual(result["golden_trajectory_false_positives"], 0)
        self.assertIs(result["catalogs_mutated"], False)

    def test_false_positive_and_false_negative_regressions_hold_promotion(self) -> None:
        """Over-broad FP hits, missed FN hits, and golden-trace FP hits automatically hold."""
        suite = _synth_regex_suite()
        overbroad_gate = {
            "check_id": "synth_overbroad_gate",
            "gate_type": "regex_exclusion",
            "patterns": [r"\bsynthetic\b"],
        }
        fp_res = evaluate_gate_ratchet_canaries(
            overbroad_gate, suite, golden_trajectories=_synth_golden_traces()
        )
        self.assertEqual(fp_res["promotion_decision"], "hold")
        self.assertGreater(fp_res["false_positive_rate"], 0.0)
        self.assertGreater(fp_res["golden_trajectory_false_positives"], 0)
        self.assertTrue(any("False-positive rate" in r for r in fp_res["hold_reasons"]))

        under_sensitive_gate = {
            "check_id": "synth_weak_gate",
            "gate_type": "regex_exclusion",
            "patterns": [r"\bnever_occurring_token\b"],
        }
        fn_res = evaluate_gate_ratchet_canaries(
            under_sensitive_gate, suite, golden_trajectories=_synth_golden_traces()
        )
        self.assertEqual(fn_res["promotion_decision"], "hold")
        self.assertEqual(fn_res["false_positive_rate"], 0.0)
        self.assertEqual(fn_res["false_negative_rate"], 1.0)
        self.assertTrue(any("False-negative rate" in r for r in fn_res["hold_reasons"]))

        golden_hit_gate = {
            "check_id": "synth_golden_hit_gate",
            "gate_type": "regex_exclusion",
            "patterns": [r"\bsynth_forbidden_marker\b", r"\bzero leaks\b"],
        }
        golden_res = evaluate_gate_ratchet_canaries(
            golden_hit_gate, suite, golden_trajectories=_synth_golden_traces()
        )
        self.assertEqual(golden_res["false_positive_rate"], 0.0)
        self.assertEqual(golden_res["false_negative_rate"], 0.0)
        self.assertEqual(golden_res["golden_trajectory_false_positives"], 1)
        self.assertEqual(golden_res["promotion_decision"], "hold")

    def test_schema_python_and_custom_evaluator_candidates_fail_closed(self) -> None:
        """Schema, python_check, custom evaluator, and broken regex rules fail closed."""
        schema_gate: dict[str, Any] = {
            "check_id": "synth_schema_gate",
            "gate_type": "schema_validation",
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["synth_key"],
                "properties": {"synth_key": {"type": "string", "minLength": 1}},
            },
        }
        schema_suite = {
            "pass_fixtures": [
                {
                    "fixture_id": "synth-s-pass",
                    "description": "Valid",
                    "payload": {"synth_key": "ok"},
                }
            ],
            "fail_fixtures": [
                {"fixture_id": "synth-s-fail", "description": "Missing", "payload": {"extra": 1}}
            ],
        }
        schema_res = evaluate_gate_ratchet_canaries(schema_gate, schema_suite)
        self.assertEqual(schema_res["promotion_decision"], "promote")

        python_gate = {
            "check_id": "synth_py_gate",
            "gate_type": "python_check",
            "forbidden_keys": ["synth_secret"],
        }
        py_suite = {
            "pass_fixtures": [
                {"fixture_id": "synth-p-pass", "description": "Safe", "payload": {"status": "ok"}}
            ],
            "fail_fixtures": [
                {
                    "fixture_id": "synth-p-fail",
                    "description": "Unsafe",
                    "payload": {"synth_secret": "x"},
                }
            ],
        }
        self.assertEqual(
            evaluate_gate_ratchet_canaries(python_gate, py_suite)["promotion_decision"],
            "promote",
        )

        def _raising_eval(_fixture: Mapping[str, Any]) -> bool:
            raise RuntimeError("synth evaluator failure")

        err_res = evaluate_gate_ratchet_canaries(python_gate, py_suite, evaluator=_raising_eval)
        self.assertEqual(err_res["promotion_decision"], "hold")
        self.assertTrue(any("RuntimeError" in r for r in err_res["hold_reasons"]))

        bad_regex = {"check_id": "synth_bad_re", "gate_type": "regex_exclusion", "patterns": ["["]}
        bad_res = evaluate_gate_ratchet_canaries(bad_regex, _synth_regex_suite())
        self.assertEqual(bad_res["promotion_decision"], "hold")
        self.assertTrue(any("invalid regex" in r for r in bad_res["hold_reasons"]))

    def test_gate_ratchet_record_enforces_shadow_verification_before_blocking(self) -> None:
        """Blocking promotion holds when shadow eval is absent or held, and passes when ok."""
        schema = load_schema(Path("catalogs/schemas/gate_ratchet_record.json"))
        suite = _synth_regex_suite()
        canary_block = {
            "canary_id": suite["canary_id"],
            "max_false_positive_rate": 0.0,
            "max_false_negative_rate": 0.0,
            "pass_fixtures": suite["pass_fixtures"],
            "fail_fixtures": suite["fail_fixtures"],
        }
        base_record = build_gate_ratchet_record(
            gap_description="Synthetic gap crossed by model outside active regex rules.",
            decision="promote_to_gate",
            rationale="Deterministic regex check enforces synthetic marker hygiene at zero tokens.",
            target_gate="synth_raw_token_gate",
            scope_files=["src/mprovenAI/harness/gates.py"],
        )
        # Missing shadow_evaluation on blocking rollout holds promotion.
        unverified = {**base_record, "rollout_mode": "blocking", "canary_suite": canary_block}
        self.assertEqual(validate_payload(unverified, schema), [])
        self.assertEqual(evaluate_gate_ratchet(unverified)["status"], "blocked")

        # Held shadow_evaluation blocks promotion.
        held_eval = evaluate_gate_ratchet_canaries(
            {
                "check_id": "synth_raw_token_gate",
                "gate_type": "regex_exclusion",
                "patterns": [r"\bsynthetic\b"],
            },
            suite,
        )
        held_rec = {
            **unverified,
            "shadow_evaluation": build_shadow_evaluation_summary(held_eval),
        }
        self.assertEqual(validate_payload(held_rec, schema), [])
        self.assertEqual(evaluate_gate_ratchet(held_rec)["status"], "blocked")

        # Passing shadow_evaluation clears promotion and validates strictly against schema.
        ok_eval = evaluate_gate_ratchet_canaries(
            suite["candidate_gate"], suite, golden_trajectories=_synth_golden_traces()
        )
        ok_rec = {
            **unverified,
            "rollout_verified": True,
            "shadow_evaluation": build_shadow_evaluation_summary(ok_eval),
        }
        self.assertEqual(validate_payload(ok_rec, schema), [])
        outcome = evaluate_gate_ratchet(ok_rec)
        self.assertEqual(outcome["status"], "accepted")
        self.assertIs(outcome["promote"], True)

    def test_runtime_pre_and_post_call_gates_honor_shadow_rollout_mode(self) -> None:
        """Active gates in rollout_mode='shadow' warn cleanly instead of blocking live steps."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            failures_path = root / "failures.json"
            failures_path.write_text(json.dumps({"failures": []}), encoding="utf-8")
            gates_path = root / "gates.json"
            shadow_gates = {
                "gates": [
                    {
                        "check_id": "synth_pre_shadow",
                        "gate_type": "regex_exclusion",
                        "execution_phase": "pre_call",
                        "blocking": True,
                        "rollout_mode": "shadow",
                        "target_scope": ["projected_context"],
                        "command_template": "python -m mprovenAI.harness.run_gates",
                        "on_fail_action": "block_step",
                        "max_gate_retries": 0,
                        "patterns": [r"\bsynth_shadow_trigger\b"],
                        "status": "active",
                    },
                    {
                        "check_id": "synth_post_shadow",
                        "gate_type": "regex_exclusion",
                        "execution_phase": "post_call",
                        "blocking": True,
                        "rollout_mode": "shadow",
                        "target_scope": ["step_decision"],
                        "command_template": "python -m mprovenAI.harness.run_gates",
                        "on_fail_action": "block_step",
                        "max_gate_retries": 0,
                        "patterns": [r"\bsynth_shadow_trigger\b"],
                        "status": "active",
                    },
                ]
            }
            gates_path.write_text(json.dumps(shadow_gates), encoding="utf-8")
            pre = evaluate_pre_call_catalog_gates(
                {"phase": "INIT"},
                "Prompt containing synth_shadow_trigger for observation.",
                harness_id="dev",
                gates_path=gates_path,
                failures_path=failures_path,
                base_dir=root,
            )
            self.assertIs(pre.blocked, False)
            self.assertTrue(any("shadow pre-call gate synth_pre_shadow" in w for w in pre.warnings))

            delta = {
                "phase_delta": "COMPLETE",
                "artifacts_added": [],
                "handoff_summary": "Outcome: synth_shadow_trigger noted in shadow mode.",
                "next_step": "verify",
            }
            ledger = {
                "phase": "COMPLETE",
                "open_questions": [],
                "artifacts": [],
                "attempt_counts": {"init": 1},
                "audit_log": [],
            }
            post = evaluate_post_call_catalog_gates(
                delta,
                ledger,
                harness_id="dev",
                gates_path=gates_path,
                failures_path=failures_path,
                base_dir=root,
            )
            self.assertIs(post.blocked, False)
            self.assertTrue(
                any("shadow post-call gate synth_post_shadow" in w for w in post.warnings)
            )

            # Switching rollout_mode to blocking enforces the exact same rule as blocking.
            shadow_gates["gates"][0]["rollout_mode"] = "blocking"
            gates_path.write_text(json.dumps(shadow_gates), encoding="utf-8")
            blocked_pre = evaluate_pre_call_catalog_gates(
                {"phase": "INIT"},
                "Prompt containing synth_shadow_trigger for blocking check.",
                harness_id="dev",
                gates_path=gates_path,
                failures_path=failures_path,
                base_dir=root,
            )
            self.assertIs(blocked_pre.blocked, True)
            self.assertEqual(blocked_pre.gate_id, "synth_pre_shadow")


class TestShadowRolloutCliAndPromotionGuards(unittest.TestCase):
    """Verify shadow rollout CLI, isolated audit logs, and one-change/PR hold guards."""

    def test_shadow_rollout_cli_evaluates_live_catalog_and_external_candidates(self) -> None:
        """--gate-ratchet-canaries passes on live catalog and holds on regressed candidate files."""
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = eval_sweep_main(["--gate-ratchet-canaries", "--split", "all"])
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertIn("Gate-Ratchet Shadow-Mode Rollout", buf.getvalue())
        self.assertIn("[PROMOTE]", buf.getvalue())

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            cand_path = root / "synth_bad_candidate.json"
            bad_entry = _synth_regex_suite()
            bad_entry["candidate_gate"]["patterns"] = [r"\bsynthetic\b"]
            cand_path.write_text(json.dumps(bad_entry), encoding="utf-8")
            log_path = root / "logs" / "synth_shadow.jsonl"
            env_patch = {
                GATE_RATCHET_LOG_ENV: str(log_path),
                "MPROVEN_QUOTA_STATE_PATH": str(root / "quota.json"),
                "MPROVEN_ROUTING_FEEDBACK_PATH": str(root / "feedback.json"),
            }
            with patch.dict(os.environ, env_patch, clear=False):
                self.assertEqual(resolve_gate_ratchet_log_path(), log_path)
                out_buf = io.StringIO()
                with redirect_stdout(out_buf):
                    rc_bad = eval_sweep_main(
                        [
                            "--gate-ratchet-canaries",
                            "--ratchet-candidate",
                            str(cand_path),
                            "--split",
                            "all",
                            "--json",
                        ]
                    )
            self.assertEqual(rc_bad, 1)
            parsed = json.loads(out_buf.getvalue())
            self.assertEqual(parsed["status"], "held")
            self.assertIn("synth_raw_token_gate", parsed["held_gate_ids"])
            self.assertIs(parsed["catalogs_mutated"], False)
            self.assertTrue(log_path.is_file())
            self.assertIn("HOLD", format_gate_ratchet_rollout_report(parsed))

            # Rejects writing shadow logs inside catalogs/.
            fake_catalogs = root / "catalogs"
            fake_catalogs.mkdir()
            with self.assertRaises(ValueError):
                evaluate_shadow_gate_rollout(
                    canary_entries=[_synth_regex_suite()],
                    golden_trajectories=_synth_golden_traces(),
                    log_path=fake_catalogs / "shadow.jsonl",
                    catalogs_dir=fake_catalogs,
                )

    def test_one_change_and_pr_boundary_hold_on_canary_regression(self) -> None:
        """One-change runner auto-reverts and PR boundary holds when shadow canaries fail."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            ws = Path(tmp_dir)
            target = ws / "synth_module.py"
            original = "VALUE = 1\n"
            target.write_text(original, encoding="utf-8")
            audit_log = ws / "audit.jsonl"
            patch_op = {
                "path": "synth_module.py",
                "action": "replace",
                "old_text": "VALUE = 1",
                "new_text": "VALUE = 2",
            }
            held_report = evaluate_shadow_gate_rollout(
                canary_entries=[
                    {
                        **_synth_regex_suite(),
                        "candidate_gate": {
                            "check_id": "synth_raw_token_gate",
                            "gate_type": "regex_exclusion",
                            "patterns": [r"\bsynthetic\b"],
                        },
                    }
                ],
                golden_trajectories=_synth_golden_traces(),
            )
            self.assertEqual(held_report["status"], "held")

            reverted = run_one_change_experiment(
                OneChangeExperimentConfig(
                    workspace_root=ws,
                    experiment_id="synth-exp-hold",
                    change_description="Synthetic gate ratchet regression check.",
                    patches=(patch_op,),
                    audit_log_path=audit_log,
                    verification_runner=lambda *_a, **_kw: {"passed": True, "duration_ms": 5},
                    gate_ratchet_runner=lambda: held_report,
                )
            )
            self.assertEqual(reverted["status"], "reverted")
            self.assertIs(reverted["reverted"], True)
            self.assertEqual(target.read_text(encoding="utf-8"), original)
            self.assertTrue(
                any("Gate-ratchet canary regression" in r for r in reverted["regression_reasons"])
            )

            # PR boundary holds when gate_ratchet_report is held and previews when ok.
            held_pr = promote_via_pr_boundary(
                PromotionRequest(
                    workspace_root=ws,
                    branch_name="feat/synth-ratchet-hold",
                    gate_ratchet_report=held_report,
                    dry_run=True,
                )
            )
            self.assertEqual(held_pr["status"], "held")

            ok_report = evaluate_shadow_gate_rollout(
                canary_entries=[_synth_regex_suite()],
                golden_trajectories=_synth_golden_traces(),
            )
            self.assertEqual(ok_report["status"], "ok")
            ok_pr = promote_via_pr_boundary(
                PromotionRequest(
                    workspace_root=ws,
                    branch_name="feat/synth-ratchet-ok",
                    gate_ratchet_report=ok_report,
                    dry_run=True,
                )
            )
            self.assertEqual(ok_pr["status"], "preview_ready")

    def test_roadmap_provenance_for_pr139_and_pr141_archive(self) -> None:
        """PR #139 merged_commit is backfilled and PR #141 slice is archived cleanly."""
        active, completed, errs = load_roadmap_slices(Path("."))
        self.assertEqual(errs, [])
        active_ids = {item["slice_id"] for item in active}
        completed_by_id = {item["slice_id"]: item for item in completed}
        self.assertNotIn("eval-gate-ratchet-canaries-and-guards", active_ids)
        self.assertIn("eval-gate-ratchet-canaries-and-guards", completed_by_id)
        self.assertEqual(completed_by_id["eval-gate-ratchet-canaries-and-guards"]["pr_ref"], "#141")
        self.assertEqual(
            completed_by_id["eval-trace-regression-loop"]["merged_commit"],
            "fe961e361722530c55886ecca7537ae4787a1a23",
        )


if __name__ == "__main__":
    unittest.main()
