"""Anti-mock regression proof 2: ready-only and lineage-aware checker selection."""

from __future__ import annotations

import unittest
from typing import Any

from adapters.eval_parts.cases import schedule_sweep_jobs
from adapters.eval_parts.digest import summarize_sweep_results
from adapters.eval_parts.job_budget_health import replacement_checker
from adapters.eval_parts.jobs import run_scheduled_jobs
from adapters.eval_parts.quarantine import slot_quarantine_state


def _slot(slot_id: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "model_id": slot_id,
        "provider": "synth_cloud_a",
        "adapter_type": "openai_compatible",
        "endpoint_url": "https://synth-a.invalid/v1",
        "upstream_model": "synth-org/synth-beta-70b",
        "api_path": "/chat/completions",
        "health_paths": ["/models"],
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "secret_ref": "secret://bitwarden/workspace/synth_a_key",
        "fallback_chain": [],
        "context_window": 32768,
        "max_output_tokens": 512,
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


def _local_slot(slot_id: str, upstream: str) -> dict[str, Any]:
    return _slot(
        slot_id,
        provider="local_gpu",
        adapter_type="ollama",
        endpoint_url="http://localhost:11434/v1",
        upstream_model=upstream,
        secret_ref=None,
        privacy_tier="local_only",
    )


class TestProof2LineageAwareReadyOnlyCheckerSelection(unittest.TestCase):
    """Checker selection excludes same-family, unauthenticated, and quarantined slots."""

    def test_same_family_and_unauthenticated_excluded_with_fallback_and_clean_skip(self) -> None:
        local_oss = _local_slot("synth_local_oss", "synth-gpt-oss:20b")
        cloud_oss = _slot("synth_cloud_oss", upstream_model="synth-org/synth-gpt-oss-120b")
        cloud_unauth = _slot(
            "synth_cloud_unauth",
            provider="synth_cloud_b",
            upstream_model="synth-org/synth-gamma-70b",
        )
        cloud_ready = _slot(
            "synth_cloud_distinct",
            provider="synth_cloud_c",
            upstream_model="synth-org/synth-delta-70b",
        )
        local_distinct = _local_slot("synth_local_distinct", "synth-epsilon:14b")
        models = {"models": [local_oss, cloud_oss, cloud_unauth, cloud_ready, local_distinct]}
        cases = [
            {
                "case_id": "c1",
                "step_name": "eval_c1",
                "prompt": "p",
                "input_text": "i",
                "checker_prompt": "c",
            }
        ]
        ups = {
            "synth_local_oss": "synth-gpt-oss:20b",
            "synth_cloud_oss": "synth-org/synth-gpt-oss-120b",
            "synth_cloud_distinct": "synth-org/synth-delta-70b",
            "synth_local_distinct": "synth-epsilon:14b",
        }
        disc_cloud = {
            "selected_slots": ["synth_local_oss", "synth_cloud_oss", "synth_cloud_distinct"],
            "all_ready_slots": [
                "synth_local_oss",
                "synth_cloud_oss",
                "synth_cloud_distinct",
                "synth_local_distinct",
            ],
            "all_ready_local_slots": ["synth_local_oss", "synth_local_distinct"],
            "local_slots": ["synth_local_oss", "synth_local_distinct"],
            "slot_upstream_models": ups,
        }
        jobs = schedule_sweep_jobs(
            disc_cloud,
            cases,
            passes=2,
            checker_slot_id=None,
            rotate_checker=True,
            models_catalog=models,
        )
        picked = [j["checker_slot_id"] for j in jobs if j["slot_id"] == "synth_local_oss"]
        self.assertEqual(picked, ["synth_cloud_distinct", "synth_cloud_distinct"])
        rep = replacement_checker(
            {
                "slot_id": "synth_local_oss",
                "checker_slot_id": "synth_cloud_distinct",
                "pass_index": 1,
            },
            {"synth_cloud_distinct"},
            disc_cloud,
            models_catalog=models,
        )
        self.assertEqual(rep, "synth_local_distinct")

        disc_fb = {
            "selected_slots": ["synth_local_oss", "synth_cloud_oss"],
            "all_ready_slots": ["synth_local_oss", "synth_cloud_oss", "synth_local_distinct"],
            "all_ready_local_slots": ["synth_local_oss", "synth_local_distinct"],
            "local_slots": ["synth_local_oss", "synth_local_distinct"],
            "slot_upstream_models": ups,
        }
        jobs_fb = schedule_sweep_jobs(
            disc_fb,
            cases,
            passes=1,
            checker_slot_id=None,
            rotate_checker=False,
            models_catalog=models,
        )
        self.assertEqual(
            [j["checker_slot_id"] for j in jobs_fb if j["slot_id"] == "synth_local_oss"],
            ["synth_local_distinct"],
        )

        disc_none = {
            "selected_slots": ["synth_local_oss"],
            "all_ready_slots": ["synth_local_oss", "synth_cloud_oss"],
            "all_ready_local_slots": ["synth_local_oss"],
            "local_slots": ["synth_local_oss"],
            "slot_upstream_models": ups,
        }
        jobs_none = schedule_sweep_jobs(
            disc_none,
            cases,
            passes=1,
            checker_slot_id=None,
            rotate_checker=False,
            models_catalog=models,
        )
        self.assertEqual(jobs_none[0]["checker_slot_id"], "")
        dispatched = 0

        def _never_call(*_a: Any, **_kw: Any) -> dict[str, Any]:
            nonlocal dispatched
            dispatched += 1
            return {}

        ctx: dict[str, Any] = {
            "local_slot_set": {"synth_local_oss"},
            "models_catalog": models,
            "backends": {},
            "preferred_secret_backend": None,
            "gate_loop_runner": _never_call,
            "custom_gate_loop_runner": True,
            "trajectory_log_path": None,
            "catalogs_dir": None,
            "discovery": {**disc_none, "scope": "all"},
            "budget_tracker": None,
            "rotate_checker": False,
            "shared_loop_kwargs": {},
        }
        runs = run_scheduled_jobs(jobs_none, ctx=ctx, max_concurrency=1)
        self.assertEqual(dispatched, 0)
        self.assertEqual(runs[0]["failure_reason"], "checker_unavailable")
        self.assertEqual(runs[0]["fault_role"], "checker")
        self.assertIsNone(runs[0]["reward_signal"])
        self.assertFalse(
            slot_quarantine_state(summarize_sweep_results(runs)["by_slot"]["synth_local_oss"])[0]
        )


if __name__ == "__main__":
    unittest.main()
