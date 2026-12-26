"""Synthetic regression tests for strictly dynamic SYS-001 end-to-end pipeline."""

from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.pipeline import (
    PipelineRequest,
    format_pipeline_summary,
    run_e2e_pipeline,
    select_pipeline_route,
)
from adapters.quota_parts.admission import TelemetryAdmissionController
from adapters.quota_parts.governor import QuotaGovernor
from adapters.quota_parts.policy import AimdPolicy

from mprovenAI.harness.gates import negative_framing_detector

_SYNTH_PATTERNS = ("x-ratelimit-remaining-*", "x-ratelimit-reset-*", "retry-after")


class _SynthClock:
    def __init__(self, now: float = 60_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _synth_slot(slot_id: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "model_id": slot_id,
        "provider": "synth-prov-alpha",
        "adapter_type": "openai_compatible",
        "endpoint_url": "https://synth-alpha.invalid/v1",
        "upstream_model": "synth-org/synth-alpha-7b",
        "api_path": "/chat/completions",
        "health_paths": ["/models"],
        "secret_ref": "secret://local_env/workspace/synth_key_a",
        "fallback_chain": [],
        "context_window": 32768,
        "max_output_tokens": 2048,
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "latency_p95_ms": 800,
        "tier": "balanced",
        "privacy_tier": "cloud_zero_retention",
        "rpm_limit": 30,
        "tpm_limit": 100000,
        "timeout_seconds": 30,
        "status": "active",
    }
    base.update(overrides)
    return base


def _approved_verdict(summary: str = "Verified clean.") -> dict[str, Any]:
    return {
        "verdict": "approved",
        "agreed": True,
        "mismatches": [],
        "unverified_claims": [],
        "scope_violations": [],
        "blocking_gate_ids": [],
        "confidence": 0.96,
        "plain_english_summary": summary,
    }


class TestSys001PipelineE2E(unittest.TestCase):
    """Verify dynamic SYS-001 E2E flow, lineage diversity, rollback, and immutability."""

    def _synth_catalogs(self) -> tuple[dict[str, Any], dict[str, Any]]:
        local_slot = _synth_slot(
            "synth-local-slot",
            provider="local_gpu",
            endpoint_url="http://localhost:11434/v1",
            upstream_model="synth-fam-a:7b-q4_k_m",
            privacy_tier="local_only",
            secret_ref=None,
            latency_p95_ms=2500,
        )
        cloud_same_lineage = _synth_slot(
            "synth-cloud-same-lin",
            provider="synth-prov-beta",
            endpoint_url="https://beta.invalid/v1",
            upstream_model="beta/synth-fam-a-7b-instruct",
            secret_ref="secret://local_env/workspace/beta_key",
            latency_p95_ms=900,
        )
        cloud_distinct = _synth_slot(
            "synth-cloud-distinct",
            provider="synth-prov-gamma",
            endpoint_url="https://gamma.invalid/v1",
            upstream_model="gamma/synth-fam-b-12b-instruct",
            secret_ref="secret://local_env/workspace/gamma_key",
            latency_p95_ms=950,
        )
        models = {"models": [local_slot, cloud_same_lineage, cloud_distinct]}
        harnesses = json.loads(Path("catalogs/harnesses.json").read_text(encoding="utf-8"))
        return models, harnesses

    def test_sys001_dynamic_e2e_advanced_and_rollback_with_zero_catalog_mutation(self) -> None:
        models, harnesses = self._synth_catalogs()
        clock = _SynthClock(60_000.0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "pkg" / "math_ops.py"
            target.parent.mkdir(parents=True)
            original = "def clamp(x: int) -> int:\n    return x\n"
            target.write_text(original, encoding="utf-8")
            trace_log = root / "ledger" / "sys001_traces.jsonl"
            db_path = root / "ledger" / "eval_warehouse.sqlite"
            gov = QuotaGovernor(
                AimdPolicy(1, 0.5, 1, 4, 30, _SYNTH_PATTERNS),
                state_path=root / "ledger" / "quota.json",
                clock=clock,
            )
            admission = TelemetryAdmissionController(
                governor=gov, loaded_local_models={"synth-fam-a:7b-q4_k_m"}, clock=clock
            )
            feedback = {
                "snapshot_at_utc": datetime.fromtimestamp(clock.now, tz=UTC).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                "pareto_frontier": ["synth-local-slot", "synth-cloud-distinct"],
                "slot_outcomes": {
                    "synth-local-slot": {
                        "sample_count": 5,
                        "pass_rate": 0.96,
                        "warm_p50_ms": 600,
                        "health_status": "healthy",
                    },
                    "synth-cloud-same-lin": {
                        "sample_count": 5,
                        "pass_rate": 0.95,
                        "median_latency_ms": 700,
                        "health_status": "healthy",
                    },
                    "synth-cloud-distinct": {
                        "sample_count": 5,
                        "pass_rate": 0.92,
                        "median_latency_ms": 800,
                        "health_status": "healthy",
                    },
                },
                "recommended_skill_bindings": [
                    {
                        "slot_id": "synth-local-slot",
                        "skill_id": "structured-diff-review",
                        "binding_status": "recommended_with_skills",
                        "skill_lift_delta": 0.2,
                        "false_positive_rate": 0.0,
                    }
                ],
            }

            def _fake_doctor(*_a: Any, **_kw: Any) -> dict[str, Any]:
                return {
                    "status": "ready",
                    "ready_local_slots": ["synth-local-slot"],
                    "ready_cloud_slots": ["synth-cloud-same-lin", "synth-cloud-distinct"],
                    "local_runtimes": [
                        {"reachable": True, "loaded_models": ["synth-fam-a:7b-q4_k_m"]}
                    ],
                }

            def _good_draft(_ctx: Mapping[str, Any]) -> dict[str, Any]:
                return {
                    "plan": "Clamp negative numbers in pkg/math_ops.py.",
                    "patches": [
                        {
                            "action": "replace",
                            "path": "pkg/math_ops.py",
                            "old_text": "    return x",
                            "new_text": "    return x if x > 0 else 0",
                        }
                    ],
                }

            def _ok_verify(*_a: Any, **_kw: Any) -> dict[str, Any]:
                return {
                    "passed": True,
                    "status": "passed",
                    "checks": [],
                    "summary": "All checks passed.",
                }

            def _ok_checker(*_a: Any, **_kw: Any) -> dict[str, Any]:
                return {
                    "status": "ok",
                    "agreement_status": "agreed",
                    "mismatch_checker": {"status": "ok", "parsed_json": _approved_verdict()},
                    "gates": {"passed": True},
                }

            req = PipelineRequest(
                task_prompt="Update clamp in pkg/math_ops.py to clamp negative inputs to zero.",
                workspace_root=root,
                target_files=("pkg/math_ops.py",),
                task_class="interactive",
                harness_id="dev",
                dry_run=True,
                external_workspace=True,
                catalog_root=Path("."),
                trajectory_log_path=trace_log,
                analytics_db_path=db_path,
            )
            receipt = run_e2e_pipeline(
                req,
                models_catalog=models,
                harnesses_catalog=harnesses,
                routing_feedback=feedback,
                admission_controller=admission,
                doctor_runner=_fake_doctor,
                drafter_callback=_good_draft,
                verification_runner=_ok_verify,
                checker_loop_runner=_ok_checker,
                now=clock.now,
            )
            self.assertEqual(receipt["status"], "ok")
            self.assertEqual(receipt["final_state"], "ADVANCED")
            self.assertEqual(
                receipt["stages_executed"],
                ["ingest", "gate", "route_admit", "execute_grade", "warehouse_feedback", "output"],
            )
            self.assertFalse(receipt["catalogs_mutated"])
            route = receipt["routing_decision"]
            self.assertEqual(route["drafter_slot_id"], "synth-local-slot")
            self.assertEqual(route["reviewers"][0]["slot_id"], "synth-cloud-distinct")
            self.assertNotEqual(
                route["drafter_lineage"], route["reviewers"][0]["canonical_lineage"]
            )
            self.assertEqual(route["recommended_skills"], ["structured-diff-review"])
            self.assertTrue(receipt["golden_trajectory_evaluation"]["passed"])
            self.assertTrue(receipt["pr_boundary"]["direct_main_push_blocked"])
            self.assertTrue(receipt["warehouse_feedback"]["analytics_projected"])
            self.assertEqual(negative_framing_detector(format_pipeline_summary(receipt)), [])

            cloud_win = select_pipeline_route(
                models_catalog=models,
                ready_slot_ids=["synth-local-slot", "synth-cloud-distinct"],
                admission=admission,
                harnesses_catalog=harnesses,
                feedback={
                    "slot_outcomes": {
                        "synth-local-slot": {
                            "sample_count": 5,
                            "pass_rate": 0.5,
                            "warm_p50_ms": 9000,
                        },
                        "synth-cloud-distinct": {
                            "sample_count": 5,
                            "pass_rate": 0.99,
                            "median_latency_ms": 400,
                        },
                    }
                },
                task_class="interactive",
                now=clock.now,
            )
            self.assertEqual(cloud_win["drafter_slot_id"], "synth-cloud-distinct")

            def _block_checker(*_a: Any, **_kw: Any) -> dict[str, Any]:
                return {
                    "status": "blocked",
                    "agreement_status": "disagreement_flagged",
                    "mismatch_checker": {
                        "status": "ok",
                        "parsed_json": {
                            **_approved_verdict("Blocked due to scope mismatch."),
                            "verdict": "blocked",
                            "agreed": False,
                            "mismatches": ["Scope mismatch"],
                        },
                    },
                    "gates": {"passed": True},
                }

            blocked = run_e2e_pipeline(
                req,
                models_catalog=models,
                harnesses_catalog=harnesses,
                routing_feedback=feedback,
                admission_controller=admission,
                doctor_runner=_fake_doctor,
                drafter_callback=_good_draft,
                verification_runner=_ok_verify,
                checker_loop_runner=_block_checker,
                now=clock.now,
            )
            self.assertEqual(blocked["final_state"], "BLOCKED")
            self.assertEqual(target.read_text(encoding="utf-8"), original)
            self.assertFalse(blocked["catalogs_mutated"])
            self.assertTrue(blocked["golden_trajectory_evaluation"]["passed"])


if __name__ == "__main__":
    unittest.main()
