"""Synthetic tests for model-grouped local scheduling and cold-load isolation."""

from __future__ import annotations

import time
import unittest
from typing import Any

from adapters.budget import CycleBudgetConfig, CycleBudgetTracker
from adapters.eval_parts.execution.jobs import run_scheduled_jobs
from adapters.eval_parts.execution.runner import run_eval_sweep
from adapters.eval_parts.execution.slow_lane import (
    LOCAL_COLD_LOAD_TIMEOUT_SECONDS,
    clamp_role_timeout_override,
    effective_job_timeout_seconds,
)
from adapters.eval_parts.scheduling.local_schedule import group_local_jobs_by_model
from adapters.eval_parts.scoring.digest import summarize_sweep_results
from adapters.eval_parts.scoring.metrics import extract_run_metric, passing_latency_ms


def _synth_slot(model_id: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "model_id": model_id,
        "provider": "synth-prov-alpha",
        "adapter_type": "openai_compatible",
        "endpoint_url": "https://synth-alpha.invalid/v1",
        "upstream_model": "synth-base-a",
        "api_path": "/chat/completions",
        "health_paths": ["/models"],
        "auth_header": None,
        "auth_scheme": None,
        "secret_ref": "secret://local_env/workspace/synth_key",
        "fallback_chain": [],
        "context_window": 32768,
        "max_output_tokens": 2048,
        "supports_structured_outputs": True,
        "supports_tool_calling": True,
        "supports_vision": False,
        "reasoning_effort": "none",
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "latency_p95_ms": 900,
        "tier": "balanced",
        "privacy_tier": "cloud_zero_retention",
        "rpm_limit": 20,
        "tpm_limit": 100000,
        "temperature": 0.0,
        "top_p": 1.0,
        "stop_sequences": [],
        "timeout_seconds": 60,
        "status": "active",
    }
    base.update(overrides)
    return base


def _synth_local_slot(model_id: str, upstream: str = "synth-tag-1") -> dict[str, Any]:
    return {
        **_synth_slot(
            model_id,
            provider="local_gpu",
            endpoint_url="http://localhost:11434/v1",
            upstream_model=upstream,
            latency_p95_ms=1500,
            timeout_seconds=120,
            secret_ref=None,
            rpm_limit=0,
            tpm_limit=0,
        ),
        "adapter_type": "ollama",
        "privacy_tier": "local_only",
    }


def _ok_loop_report(tag: str, latency_ms: int) -> dict[str, Any]:
    return {
        "status": "ok",
        "agreement_status": "agreed",
        "drafter": {"status": "ok", "upstream_model": tag, "latency_ms": latency_ms},
        "mismatch_checker": {
            "status": "ok",
            "parsed_json": {
                "verdict": "approved",
                "agreed": True,
                "mismatches": [],
                "unverified_claims": [],
                "scope_violations": [],
                "blocking_gate_ids": [],
                "confidence": 0.95,
                "plain_english_summary": "Verified clean.",
            },
        },
        "gates": {"passed": True},
        "metrics": {"total_latency_ms": latency_ms},
        "rl_trajectory_record": {"reward_signal": 1.0},
    }


class TestLocalModelGroupingAndColdLoadIsolation(unittest.TestCase):
    """Verify full per-tag case batching and cold-load latency/timeout isolation."""

    def test_batches_all_cases_per_tag_and_excludes_cold_load_from_steady_latency(self) -> None:
        tags = ["synth-tag-1", "synth-tag-2", "synth-tag-3", "synth-tag-4"]
        jobs = [
            {
                "pass_index": 1,
                "slot_id": "synth-local-gpu",
                "upstream_model_override": None if tag == tags[0] else tag,
                "display_slot_id": (
                    "synth-local-gpu" if tag == tags[0] else f"synth-local-gpu[{tag}]"
                ),
                "checker_slot_id": "synth-local-gpu",
                "tested_role": "drafter",
                "case": {"case_id": f"synth-c{idx}", "step_name": f"synth_step_{idx}"},
            }
            for idx in range(1, 7)
            for tag in tags
        ]
        cloud, grouped = group_local_jobs_by_model(
            jobs,
            local_slots={"synth-local-gpu"},
            resolved_local={"synth-local-gpu": tags[0]},
        )
        self.assertEqual(cloud, [])
        seen_tags = [str(j.get("upstream_model_override") or tags[0]) for j in grouped]
        self.assertEqual(seen_tags, [t for t in tags for _ in range(6)])
        cold_flags = [bool(j.get("local_cold_load")) for j in grouped]
        self.assertEqual(cold_flags, [idx == 0 for _ in tags for idx in range(6)])

        runs = [
            extract_run_metric(job, _ok_loop_report(tag, 42_000 if job["local_cold_load"] else 120))
            for job, tag in zip(grouped, seen_tags, strict=True)
        ]
        self.assertIsNone(passing_latency_ms(runs[0]))
        self.assertEqual(passing_latency_ms(runs[0], include_cold_load=True), 42_000)
        self.assertEqual(passing_latency_ms(runs[1]), 120)
        self.assertIsNone(runs[0]["steady_state_latency_ms"])
        self.assertEqual(runs[1]["steady_state_latency_ms"], 120)

        summary = summarize_sweep_results(runs)
        primary_stats = summary["by_slot"]["synth-local-gpu"]
        self.assertEqual(primary_stats["median_latency_ms"], 120.0)
        self.assertEqual(primary_stats["cold_load_runs"], 1)
        self.assertEqual(primary_stats["cold_load_latency_ms"], 42000.0)

    def test_loopback_local_slots_keep_cold_load_headroom_outside_cloud_clamping(self) -> None:
        local_slot = _synth_local_slot("synth-local-gpu", "synth-tag-1")
        cloud_slot = _synth_slot("synth-cloud-slow", latency_p95_ms=3000, timeout_seconds=90)
        now_box = [100.0]
        tracker = CycleBudgetTracker(
            CycleBudgetConfig(
                max_wall_clock_seconds=40.0,
                max_latency_ms=20_000,
                halt_conditions=("wall_clock_cap_reached",),
            ),
            clock=lambda: now_box[0],
        )
        now_box[0] = 125.0
        ctx: dict[str, Any] = {
            "local_slot_set": {"synth-local-gpu"},
            "models_catalog": {"models": [local_slot, cloud_slot]},
            "job_timeout_seconds": 10.0,
        }
        self.assertEqual(
            effective_job_timeout_seconds(ctx, tracker, slot_id="synth-cloud-slow"), 10.0
        )
        self.assertEqual(
            effective_job_timeout_seconds(
                ctx, tracker, slot_id="synth-local-gpu", is_cold_load=False
            ),
            120.0,
        )
        self.assertEqual(
            effective_job_timeout_seconds(
                ctx, tracker, slot_id="synth-local-gpu", is_cold_load=True
            ),
            LOCAL_COLD_LOAD_TIMEOUT_SECONDS,
        )
        raised = clamp_role_timeout_override(
            {"timeout_seconds": 120}, LOCAL_COLD_LOAD_TIMEOUT_SECONDS, allow_raise=True
        )
        assert raised is not None
        self.assertEqual(raised["timeout_seconds"], int(LOCAL_COLD_LOAD_TIMEOUT_SECONDS))

        now_box[0] = 150.0
        self.assertEqual(
            effective_job_timeout_seconds(
                ctx, tracker, slot_id="synth-local-gpu", is_cold_load=True
            ),
            0.0,
        )

        def slow_cold_loop(_p: str, _i: str, **kw: Any) -> dict[str, Any]:
            if kw.get("drafter_slot_id") == "synth-local-gpu":
                time.sleep(0.12)
            return _ok_loop_report("synth-tag-1", 120)

        run_ctx: dict[str, Any] = {
            "local_slot_set": {"synth-local-gpu"},
            "models_catalog": {"models": [local_slot]},
            "backends": {},
            "preferred_secret_backend": None,
            "gate_loop_runner": slow_cold_loop,
            "custom_gate_loop_runner": True,
            "trajectory_log_path": None,
            "catalogs_dir": None,
            "discovery": {"scope": "local"},
            "budget_tracker": None,
            "job_timeout_seconds": 0.04,
            "rotate_checker": False,
            "shared_loop_kwargs": {},
        }
        job = {
            "pass_index": 1,
            "tested_role": "drafter",
            "slot_id": "synth-local-gpu",
            "display_slot_id": "synth-local-gpu",
            "checker_slot_id": "synth-local-gpu",
            "case": {
                "case_id": "synth-cold",
                "step_name": "synth_cold",
                "prompt": "p",
                "input_text": "i",
                "checker_prompt": "cp",
            },
        }
        runs = run_scheduled_jobs([job], ctx=run_ctx, max_concurrency=2)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["status"], "ok")
        self.assertNotEqual(runs[0]["failure_reason"], "provider_timeout")
        self.assertTrue(runs[0]["local_cold_load"])

    def test_run_eval_sweep_local_scope_groups_tags_and_reports_cold_load(self) -> None:
        models = {"models": [_synth_local_slot("synth-local-gpu", "synth-tag-1")]}
        seen: list[str] = []

        def fake_doctor(*_a: Any, **_k: Any) -> dict[str, Any]:
            return {
                "status": "ready_local_only",
                "ready_local_slots": ["synth-local-gpu"],
                "ready_cloud_slots": [],
                "paused_slots": [],
                "discovered_local_models": ["synth-tag-1", "synth-tag-2"],
                "resolved_local_models": {"synth-local-gpu": "synth-tag-1"},
                "resolved_local_endpoints": {"synth-local-gpu": "http://localhost:11434/v1"},
                "local_runtimes": [
                    {
                        "adapter_type": "ollama",
                        "slot_ids": ["synth-local-gpu"],
                        "endpoint_url": "http://localhost:11434/v1",
                        "reachable": True,
                        "installed_models": ["synth-tag-1", "synth-tag-2"],
                    }
                ],
                "slot_diagnostics": [],
                "usage_snapshot": None,
            }

        def fake_loop(_p: str, _i: str, **kw: Any) -> dict[str, Any]:
            tag = str((kw.get("drafter_overrides") or {}).get("upstream_model") or "synth-tag-1")
            seen.append(tag)
            return _ok_loop_report(tag, 35_000 if seen.count(tag) == 1 else 90)

        report = run_eval_sweep(
            scope="local",
            passes=1,
            max_cases=3,
            include_roles=True,
            models_catalog=models,
            secrets_catalog={"adapters": []},
            roles_catalog={
                "roles": [
                    {"role_id": f"synth-r{i}", "role_name": f"R{i}", "description": "d"}
                    for i in (1, 2)
                ]
            },
            doctor_runner=fake_doctor,
            gate_loop_runner=fake_loop,
            job_timeout_seconds=0.05,
        )
        self.assertEqual(seen, ["synth-tag-1"] * 3 + ["synth-tag-2"] * 3)
        self.assertEqual(report["summary"]["by_slot"]["synth-local-gpu"]["median_latency_ms"], 90.0)
        self.assertEqual(report["summary"]["by_slot"]["synth-local-gpu"]["cold_load_runs"], 1)
        self.assertFalse(report["catalogs_mutated"])


if __name__ == "__main__":
    unittest.main()
