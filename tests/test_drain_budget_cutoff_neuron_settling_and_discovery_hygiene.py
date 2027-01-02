"""Anti-mock regression proofs for Issues #238 and #240."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters.cli import build_unified_cli_parser
from adapters.eval_parts.jobs import run_scheduled_jobs
from adapters.eval_parts.modality import classify_model_modality
from adapters.eval_parts.runner import run_eval_sweep
from adapters.onboarding_parts.provider_cache import save_provider_models_cache
from adapters.onboarding_parts.provider_probe_helpers import partition_discovered_models
from adapters.quota_engine.catalog import load_provider_quotas_catalog
from adapters.quota_engine.compat_bridge import handle_drain
from adapters.quota_engine.drain.budget_ledger import SessionBudgetLedger
from adapters.quota_engine.drain.discovery import collect_drain_discovery_candidates
from adapters.quota_engine.drain.helpers import (
    diverse_checker_for_slot,
    is_scarce_quota,
    resolve_drain_worker_count,
)
from adapters.quota_engine.drain.modes import _default_calibrate, _default_work
from adapters.quota_engine.drain.planner import _resolve_lane_budget, build_drain_plan
from adapters.quota_engine.drain.preflight import did_drain_result_consume_call
from adapters.quota_engine.drain.runner import execute_drain_waves
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_engine.sqlite_store import RuntimeStateStore

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.validate import load_schema, validate_payload

_SYNTH_EP_A = "https://synth-alpha.invalid/v1"
_SYNTH_EP_B = "https://synth-beta.invalid/v1"
_SYNTH_EP_ROUTER = "https://synth-router.invalid/v1"
_SYNTH_EP_NEURON = "https://synth-neurons.invalid/v1"


def _synth_slot(
    sid: str,
    prov: str,
    ep: str,
    upstream: str,
    *,
    cost: float = 0.0,
) -> dict[str, Any]:
    return {
        "model_id": sid,
        "slot_kind": "concrete",
        "adapter_type": "openai_compatible",
        "provider": prov,
        "endpoint_url": ep,
        "upstream_model": upstream,
        "api_path": "/chat/completions",
        "max_output_tokens": 512,
        "cost_per_1m_input": cost,
        "cost_per_1m_output": cost,
        "privacy_tier": "cloud_zero_retention",
        "status": "active",
    }


def _synth_quota_payload() -> dict[str, Any]:
    return {
        "schema_maturity": "provisional",
        "scarcity_policy": {
            "scarce_rpd_ceiling": 100,
            "utilization_ramp_hours_before_reset": 4.0,
            "interactive_reserve_ratio": 0.2,
            "default_upstream_burst_cooldown_seconds": 120,
        },
        "offline_drain_policy": {
            "default_wake_buffer_minutes": 15,
            "default_max_cost_usd": 0.0,
            "allow_post_reset_budget_by_default": False,
            "default_modes": ["calibrate", "work", "mixed"],
            "max_consecutive_infra_errors_per_model": 3,
        },
        "providers": [
            {
                "provider_id": "synth_neurons",
                "tier": "free",
                "limit_scope": "account_wide",
                "count_failed_requests_against_quota": False,
                "reset_timezone": "UTC",
                "account_windows": [
                    {
                        "window_name": "daily_neurons",
                        "metric": "neurons",
                        "limit": 10000,
                        "reset_policy": "calendar_midnight_tz",
                        "timezone": "UTC",
                    }
                ],
                "model_default_windows": [],
                "status": "active",
            },
            {
                "provider_id": "synth_tokens",
                "tier": "free",
                "limit_scope": "account_wide",
                "count_failed_requests_against_quota": False,
                "reset_timezone": "UTC",
                "account_windows": [
                    {
                        "window_name": "daily_tokens",
                        "metric": "tokens",
                        "limit": 10000,
                        "reset_policy": "calendar_midnight_tz",
                        "timezone": "UTC",
                    }
                ],
                "model_default_windows": [],
                "status": "active",
            },
            {
                "provider_id": "synth_router",
                "tier": "free",
                "limit_scope": "hybrid",
                "count_failed_requests_against_quota": False,
                "reset_timezone": "UTC",
                "account_windows": [
                    {
                        "window_name": "free_rpd",
                        "metric": "requests",
                        "limit": 500,
                        "reset_policy": "calendar_midnight_tz",
                        "timezone": "UTC",
                    }
                ],
                "model_default_windows": [],
                "free_model_id_patterns": [":free", "synth_router/free"],
                "status": "active",
            },
            {
                "provider_id": "synth_per_model",
                "tier": "free",
                "limit_scope": "per_model",
                "count_failed_requests_against_quota": False,
                "reset_timezone": "UTC",
                "account_windows": [],
                "model_default_windows": [
                    {
                        "window_name": "rpd",
                        "metric": "requests",
                        "limit": 1000,
                        "reset_policy": "calendar_midnight_tz",
                        "timezone": "UTC",
                    }
                ],
                "status": "active",
            },
        ],
    }


def _synth_benchmarks(case_count: int = 5) -> dict[str, Any]:
    cases = [
        {
            "case_id": f"synth_case_{i}",
            "suite_id": "synth_suite",
            "domain": "schema_compliance",
            "split": "dev",
            "prompt": f"Emit JSON for synth case {i}.",
            "input_text": f"synth input {i}",
            "checker_prompt": "Verify JSON.",
            "rubric": {
                "checks": [
                    {
                        "check_id": "synth_schema",
                        "grader": "schema",
                        "required_keys": ["verdict"],
                    }
                ]
            },
        }
        for i in range(case_count)
    ]
    return {
        "suites": [{"suite_id": "synth_suite", "status": "active"}],
        "cases": cases,
    }


def _ok_gate_loop_report(slot_id: str) -> dict[str, Any]:
    return {
        "status": "ok",
        "agreement_status": "agreed",
        "drafter": {
            "status": "ok",
            "model_id": slot_id,
            "latency_ms": 15,
            "input_tokens": 20,
            "output_tokens": 30,
            "estimated_cost_usd": 0.0,
            "output_text": json.dumps({"verdict": "approved"}),
        },
        "mismatch_checker": {"status": "ok", "latency_ms": 10},
        "gates": {"passed": True},
        "metrics": {"total_latency_ms": 25},
        "rl_trajectory_record": {
            "harness_id": "dev",
            "step_name": "eval_synth",
            "phase_before": "DRAFT_AND_CHECK",
            "phase_after": "REVIEWED",
            "status": "reviewed",
            "reward_signal": 1.0,
            "goal_complexity": "standard",
            "failure_ids": [],
        },
    }


def _synth_job(idx: int) -> dict[str, Any]:
    return {
        "pass_index": 1,
        "tested_role": "drafter",
        "slot_id": "synth_drafter",
        "display_slot_id": "synth_drafter",
        "checker_slot_id": "synth_checker",
        "case": {
            "case_id": f"synth_job_{idx}",
            "step_name": f"eval_synth_{idx}",
            "prompt": "Emit JSON.",
            "input_text": f"payload {idx}",
            "checker_prompt": "Check JSON.",
            "suite_id": "synth_suite",
            "domain": "schema_compliance",
            "split": "dev",
            "rubric": {"checks": []},
        },
    }


class TestDrainBudgetCutoffNeuronSettlingAndDiscoveryHygiene(unittest.TestCase):
    """Anti-mock regression proofs covering Issues #238 and #240."""

    def _make_engine(self, clock_box: list[datetime]) -> UnifiedQuotaEngine:
        cat = load_provider_quotas_catalog(payload=_synth_quota_payload())
        store = RuntimeStateStore(db_path=":memory:")
        self.addCleanup(store.close)
        return UnifiedQuotaEngine(catalog=cat, store=store, clock=lambda: clock_box[0])

    def test_proof1a_intra_sweep_budget_cap_and_remaining_session_budget_wiring(self) -> None:
        ledger = SessionBudgetLedger()
        capped_item = {
            "provider": "synth_per_model",
            "upstream_model": "synth_m1",
            "session_budget_cap": 3,
            "budget_scope_key": "model:synth_per_model:synth_m1",
            "window_metric": "requests",
        }
        uncapped_item = {
            "provider": "synth_per_model",
            "upstream_model": "synth_m2",
            "session_budget_cap": None,
            "budget_scope_key": None,
        }
        self.assertEqual(ledger.remaining_budget(capped_item), 3)
        self.assertIsNone(ledger.remaining_budget(uncapped_item))
        ledger.reserve(capped_item)
        self.assertEqual(ledger.remaining_budget(capped_item), 2)
        ledger.settle(capped_item, "done", {"trials_recorded": 1})
        self.assertEqual(ledger.remaining_budget(capped_item), 2)

        # Verify execute_drain_waves attaches remaining_session_budget onto dispatched items.
        now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
        eng = self._make_engine([now])
        ends = now + timedelta(hours=2)
        plan: dict[str, Any] = {
            "mode": "calibrate",
            "started_at_utc": now.isoformat().replace("+00:00", "Z"),
            "ends_at_utc": ends.isoformat().replace("+00:00", "Z"),
            "effective_stop_utc": ends.isoformat().replace("+00:00", "Z"),
            "wake_buffer_minutes": 0,
            "use_post_reset_budget": False,
            "max_cost_usd": 0.0,
            "max_consecutive_infra_errors_per_model": 3,
            "expiring_first_wave": [],
            "standard_cloud_wave": [
                {
                    "slot_id": "synth_s1",
                    "provider": "synth_per_model",
                    "upstream_model": "synth_m1",
                    "limit_scope": "per_model",
                    "lane_key": "synth_per_model:synth_m1",
                    "remaining_requests": 20,
                    "limit_requests": 20,
                    "pacing_layer": "activation_bootstrap",
                    "session_budget_cap": 2,
                    "budget_scope_key": "model:synth_per_model:synth_m1",
                    "window_metric": "requests",
                }
            ],
            "local_lanes": [],
        }
        session = {"session_id": "drain_synth_p1a", "status": "running"}
        seen_rem: list[int | None] = []

        def track_runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
            seen_rem.append(item.get("remaining_session_budget"))
            return {"succeeded": True, "status_code": 200, "trials_recorded": 1}

        execute_drain_waves(
            eng,
            plan,
            session,
            job_runner=track_runner,
            max_iterations=5,
            max_parallel_lanes=1,
            warehouse_projector=lambda: {"rows_ingested": 2},
        )
        self.assertEqual(seen_rem, [2, 1])

        # Verify real _default_calibrate() -> run_eval_sweep() enforces max_iterations=2.
        drafter = _synth_slot("synth_drafter", "synth_per_model", _SYNTH_EP_A, "synth_d_model")
        checker = _synth_slot("synth_checker", "synth_router", _SYNTH_EP_B, "synth_c_model")
        models = {"models": [drafter, checker]}
        dispatched_cases: list[str] = []

        def fake_doctor(*_a: Any, **_kw: Any) -> dict[str, Any]:
            return {
                "status": "ready",
                "ready_local_slots": [],
                "ready_cloud_slots": ["synth_drafter", "synth_checker"],
                "resolved_secret_backends": {},
                "slot_diagnostics": [],
            }

        def fake_gate_loop(_prompt: str, _inp: str, **kw: Any) -> dict[str, Any]:
            dispatched_cases.append(str(kw.get("step_name") or ""))
            return _ok_gate_loop_report("synth_drafter")

        real_sweep = run_eval_sweep
        forwarded_budget: list[Any] = []

        def spy_real_sweep(**kw: Any) -> dict[str, Any]:
            forwarded_budget.append(kw.get("budget_config"))
            kw["doctor_runner"] = fake_doctor
            kw["gate_loop_runner"] = fake_gate_loop
            kw["include_roles"] = False
            kw["include_skills"] = False
            kw["include_formats"] = False
            kw["include_reviewer_canaries"] = False
            kw["max_cases"] = 5
            kw["split"] = "dev"
            return real_sweep(**kw)

        with tempfile.TemporaryDirectory() as tmp:
            item = {
                "slot_id": "synth_drafter",
                "provider": "synth_per_model",
                "upstream_model": "synth_d_model",
                "checker_slot_id": "synth_checker",
                "remaining_session_budget": 2,
            }
            with patch("adapters.eval_sweep.run_eval_sweep", side_effect=spy_real_sweep):
                res = _default_calibrate(
                    item,
                    "synth_checker",
                    models,
                    None,
                    Path(tmp) / "traces.jsonl",
                    runtime_opts={"benchmarks_catalog": _synth_benchmarks(5)},
                )
        self.assertEqual(forwarded_budget, [{"max_iterations": 2}])
        self.assertEqual(len(dispatched_cases), 2)
        self.assertEqual(res["trials_recorded"], 2)

    def test_proof1b_cooperative_stop_event_and_deadline_cutoff_between_trials(self) -> None:
        drafter = _synth_slot("synth_drafter", "synth_per_model", _SYNTH_EP_A, "synth_d_model")
        checker = _synth_slot("synth_checker", "synth_router", _SYNTH_EP_B, "synth_c_model")
        models = {"models": [drafter, checker]}
        jobs = [_synth_job(i) for i in range(5)]

        # (i) Cooperative stop_event triggered during job 1 stops jobs 2..5.
        stop_ev = threading.Event()
        ran_ev: list[str] = []

        def stop_after_first(_p: str, _i: str, **kw: Any) -> dict[str, Any]:
            ran_ev.append(str(kw.get("step_name") or ""))
            stop_ev.set()
            return _ok_gate_loop_report("synth_drafter")

        ctx_ev: dict[str, Any] = {
            "local_slot_set": set(),
            "models_catalog": models,
            "backends": {},
            "preferred_secret_backend": None,
            "trajectory_log_path": None,
            "gate_loop_runner": stop_after_first,
            "custom_gate_loop_runner": True,
            "shared_loop_kwargs": {"models_catalog": models},
            "stop_event": stop_ev,
        }
        runs_ev = run_scheduled_jobs(jobs, ctx=ctx_ev, max_concurrency=1)
        self.assertEqual(len(ran_ev), 1)
        self.assertEqual(len(runs_ev), 1)

        # (ii) Cooperative deadline_utc reached after job 1 stops jobs 2..5 cleanly.
        t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
        clock = [t0]
        ran_dl: list[str] = []

        def advance_past_deadline(_p: str, _i: str, **kw: Any) -> dict[str, Any]:
            ran_dl.append(str(kw.get("step_name") or ""))
            clock[0] = t0 + timedelta(minutes=10)
            return _ok_gate_loop_report("synth_drafter")

        ctx_dl: dict[str, Any] = {
            "local_slot_set": set(),
            "models_catalog": models,
            "backends": {},
            "preferred_secret_backend": None,
            "trajectory_log_path": None,
            "gate_loop_runner": advance_past_deadline,
            "custom_gate_loop_runner": True,
            "shared_loop_kwargs": {"models_catalog": models},
            "deadline_utc": t0 + timedelta(minutes=5),
            "clock": lambda: clock[0],
        }
        runs_dl = run_scheduled_jobs(jobs, ctx=ctx_dl, max_concurrency=1)
        self.assertEqual(len(ran_dl), 1)
        self.assertEqual(len(runs_dl), 1)

        # (iii) execute_drain_waves sets stop_event on cutoff and on KeyboardInterrupt.
        eng = self._make_engine([t0])
        ends = t0 + timedelta(minutes=5)
        plan: dict[str, Any] = {
            "mode": "calibrate",
            "started_at_utc": t0.isoformat().replace("+00:00", "Z"),
            "ends_at_utc": ends.isoformat().replace("+00:00", "Z"),
            "effective_stop_utc": ends.isoformat().replace("+00:00", "Z"),
            "wake_buffer_minutes": 0,
            "use_post_reset_budget": False,
            "max_cost_usd": 0.0,
            "max_consecutive_infra_errors_per_model": 3,
            "expiring_first_wave": [],
            "standard_cloud_wave": [
                {
                    "slot_id": "synth_drafter",
                    "provider": "synth_per_model",
                    "upstream_model": "synth_d_model",
                    "limit_scope": "per_model",
                    "lane_key": "synth_per_model:synth_d_model",
                    "remaining_requests": 50,
                    "limit_requests": 50,
                }
            ],
            "local_lanes": [],
        }
        sess = {"session_id": "drain_synth_cutoff", "status": "running"}

        seen_events_cutoff: list[threading.Event] = []
        clock_cut = [t0]

        def cutoff_runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
            ev = item.get("stop_event")
            if isinstance(ev, threading.Event):
                seen_events_cutoff.append(ev)
            clock_cut[0] = ends + timedelta(seconds=1)
            return {"succeeded": True, "status_code": 200, "trials_recorded": 1}

        execute_drain_waves(
            eng,
            plan,
            sess,
            job_runner=cutoff_runner,
            clock=lambda: clock_cut[0],
            max_parallel_lanes=1,
            warehouse_projector=lambda: {"rows_ingested": 1},
        )
        self.assertEqual(len(seen_events_cutoff), 1)
        self.assertTrue(seen_events_cutoff[0].is_set())

        seen_events_kb: list[threading.Event] = []

        def kb_runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
            ev = item.get("stop_event")
            if isinstance(ev, threading.Event):
                seen_events_kb.append(ev)
            raise KeyboardInterrupt

        metrics_kb = execute_drain_waves(
            eng,
            plan,
            sess,
            job_runner=kb_runner,
            clock=lambda: t0,
            max_parallel_lanes=1,
            warehouse_projector=lambda: {"rows_ingested": 0},
        )
        self.assertTrue(metrics_kb.get("interrupted"))
        self.assertEqual(len(seen_events_kb), 1)
        self.assertTrue(seen_events_kb[0].is_set())

    def test_proof1c_default_work_emits_trials_recorded_for_checker_skipped_budget_settling(
        self,
    ) -> None:
        drafter = _synth_slot("synth_drafter", "synth_per_model", _SYNTH_EP_A, "synth_d_model")
        checker = _synth_slot("synth_checker", "synth_router", _SYNTH_EP_B, "synth_c_model")
        models = {"models": [drafter, checker]}
        item = {
            "slot_id": "synth_drafter",
            "provider": "synth_per_model",
            "upstream_model": "synth_d_model",
            "session_budget_cap": 1,
            "budget_scope_key": "model:synth_per_model:synth_d_model",
            "window_metric": "requests",
        }
        checker_fault_report = {
            "status": "blocked",
            "drafter": {
                "status": "ok",
                "input_tokens": 30,
                "output_tokens": 45,
                "estimated_cost_usd": 0.0,
            },
            "mismatch_checker": {
                "status": "error",
                "error": {"failure_id": "provider_timeout", "status_code": 504},
            },
            "gates": {"passed": True, "failed_checks": []},
        }
        with patch(
            "adapters.model_check_parts.gate_loop.run_drafter_checker_gate_loop",
            return_value=checker_fault_report,
        ):
            res = _default_work(item, "synth_checker", models, None)
        self.assertEqual(res["trials_recorded"], 1)
        self.assertTrue(res["checker_only_fault"])
        self.assertTrue(res["drafter_succeeded"])
        self.assertTrue(did_drain_result_consume_call("checker_skipped", res))

        ledger = SessionBudgetLedger()
        ledger.reserve(item)
        ledger.settle(item, "checker_skipped", res)
        self.assertEqual(ledger.used["model:synth_per_model:synth_d_model"], 1)
        self.assertFalse(ledger.is_open(item))

    def test_proof2_neuron_and_token_unit_settling_in_session_budget_ledger(self) -> None:
        # 2% of 24h elapsed at eff_stop (00:28:48Z) -> floor(10000 * 0.02) = 200 neurons cap!
        start = datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC)
        eff_stop = datetime(2026, 6, 1, 0, 28, 48, tzinfo=UTC)
        eng = self._make_engine([start])
        neuron_slot = _synth_slot(
            "synth_cf_slot", "synth_neurons", _SYNTH_EP_NEURON, "synth_cf_chat"
        )
        plan = build_drain_plan(
            eng,
            {"models": [neuron_slot]},
            mode="calibrate",
            started_at_utc=start,
            ends_at_utc=eff_stop,
            wake_buffer_minutes=0,
            include_discovered_candidates=False,
        )
        std = plan["standard_cloud_wave"]
        self.assertEqual(len(std), 1)
        self.assertEqual(std[0]["window_metric"], "neurons")
        self.assertEqual(std[0]["session_budget_cap"], 200)

        # Direct ledger check: 1000 tokens -> 100 neurons via window_usage_delta.
        ledger = SessionBudgetLedger()
        bkey = std[0]["budget_scope_key"]
        ledger.reserve(std[0])
        ledger.settle(std[0], "done", {"trials_recorded": 1, "total_tokens": 1000})
        self.assertEqual(ledger.used[bkey], 100)
        self.assertEqual(ledger.remaining_budget(std[0]), 100)
        self.assertTrue(ledger.is_open(std[0]))

        ledger.reserve(std[0])
        ledger.settle(std[0], "done", {"trials_recorded": 1, "total_tokens": 1000})
        self.assertEqual(ledger.used[bkey], 200)
        self.assertEqual(ledger.remaining_budget(std[0]), 0)
        self.assertFalse(ledger.is_open(std[0]))

        # End-to-end execute_drain_waves stops after exactly 2 calls (200 neurons).
        calls = {"n": 0}

        def neuron_runner(_item: Mapping[str, Any]) -> Mapping[str, Any]:
            calls["n"] += 1
            return {
                "succeeded": True,
                "status_code": 200,
                "trials_recorded": 1,
                "total_tokens": 1000,
            }

        sess = {"session_id": "drain_synth_neurons", "status": "running"}
        metrics = execute_drain_waves(
            eng,
            plan,
            sess,
            job_runner=neuron_runner,
            clock=lambda: start,
            max_iterations=10,
            max_parallel_lanes=1,
            warehouse_projector=lambda: {"rows_ingested": 2},
        )
        self.assertEqual(calls["n"], 2)
        self.assertEqual(metrics["jobs_completed"], 2)

        # Token-metered window settles in exact token units.
        tok_item = {
            "provider": "synth_tokens",
            "upstream_model": "synth_tok_chat",
            "window_metric": "tokens",
            "window_name": "daily_tokens",
            "session_budget_cap": 1500,
            "budget_scope_key": "account:synth_tokens",
        }
        tok_ledger = SessionBudgetLedger()
        tok_ledger.reserve(tok_item)
        tok_ledger.settle(tok_item, "done", {"trials_recorded": 1, "total_tokens": 1500})
        self.assertEqual(tok_ledger.used["account:synth_tokens"], 1500)
        self.assertFalse(tok_ledger.is_open(tok_item))

    def test_proof3_declarative_free_only_discovery_filter_and_live_schema(self) -> None:
        schema = load_schema(Path("catalogs/schemas/provider_quotas.json"))
        live_pq, err = load_catalog_payload(Path("catalogs/provider_quotas.json"))
        self.assertIsNone(err)
        assert live_pq is not None
        self.assertEqual(validate_payload(live_pq, schema), [])
        live_cat = load_provider_quotas_catalog()
        or_spec = live_cat.get_provider("openrouter")
        assert or_spec is not None
        self.assertTrue(or_spec.free_model_id_patterns)
        self.assertTrue(live_cat.is_free_discovery_model("openrouter", "synth_org/synth-m:free"))
        self.assertTrue(live_cat.is_free_discovery_model("openrouter", "openrouter/free"))
        self.assertFalse(live_cat.is_free_discovery_model("openrouter", "synth_org/synth-paid"))

        now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
        eng = self._make_engine([now])
        base = _synth_slot(
            "synth_router_base", "synth_router", _SYNTH_EP_ROUTER, "synth_router/base:free"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_path = root / "provider_models_cache.json"
            ret_path = root / "models_retired.json"
            ret_path.write_text(json.dumps({"retired_models": []}), encoding="utf-8")
            save_provider_models_cache(
                cache_path,
                {
                    "version": 1,
                    "ttl_seconds": 86400,
                    "providers": {
                        f"synth_router|{_SYNTH_EP_ROUTER}": {
                            "provider": "synth_router",
                            "endpoint_url": _SYNTH_EP_ROUTER,
                            "reachable": True,
                            "discovered_models": [
                                "synth_router/base:free",
                                "synth_org/synth_paid_model",
                                "synth_org/synth_another_paid",
                                "synth_org/synth_free_model:free",
                                "synth_router/free",
                            ],
                        }
                    },
                },
            )
            common_kw: dict[str, Any] = {
                "started": now,
                "eff_stop": now + timedelta(hours=4),
                "local_tz": UTC,
                "resolve_budget_fn": _resolve_lane_budget,
                "is_scarce_fn": is_scarce_quota,
                "diverse_checker_fn": diverse_checker_for_slot,
                "provider_cache_path": cache_path,
                "retired_models_path": ret_path,
                "workspace_root": root,
                "min_samples": 3,
            }
            exp0, std0 = collect_drain_discovery_candidates(
                eng, [base], max_cost_usd=0.0, **common_kw
            )
            queued_free = {r["upstream_model"] for r in (*exp0, *std0)}
            self.assertEqual(queued_free, {"synth_org/synth_free_model:free", "synth_router/free"})

            exp_paid, std_paid = collect_drain_discovery_candidates(
                eng, [base], max_cost_usd=5.0, **common_kw
            )
            queued_all = {r["upstream_model"] for r in (*exp_paid, *std_paid)}
            self.assertIn("synth_org/synth_paid_model", queued_all)
            self.assertIn("synth_org/synth_free_model:free", queued_all)

    def test_proof4_non_chat_modality_deferral_patterns_park_specialized_models(self) -> None:
        schema = load_schema(Path("catalogs/schemas/onboarding_profiles.json"))
        live_prof, err = load_catalog_payload(Path("catalogs/onboarding_profiles.json"))
        self.assertIsNone(err)
        assert live_prof is not None
        self.assertEqual(validate_payload(live_prof, schema), [])

        non_chat_samples = (
            "synth-lyria-realtime-exp",
            "synth-flash-live",
            "live-synth-audio-2",
            "synth-robotics-er-1.5",
            "synth-genie-4-preview",
            "synth-computer-use-preview",
            "synth-deep-research-pro",
            "aqa",
            "models/aqa",
        )
        for mid in non_chat_samples:
            mod = classify_model_modality(mid, catalogs_dir=Path("catalogs"))
            self.assertNotEqual(mod, "chat", f"expected {mid!r} to classify as non-chat")

        chat_samples = ("synth-deliver-chat-8b", "synth-aquarium-chat-7b", "synth-general-chat")
        for mid in chat_samples:
            self.assertEqual(classify_model_modality(mid, catalogs_dir=Path("catalogs")), "chat")

        buckets = partition_discovered_models(
            "synth_prov",
            [*non_chat_samples, *chat_samples],
            {},
            cataloged=set(),
            retired=set(),
            watchlisted_or_excluded=set(),
            evaluated=set(),
            catalogs_dir=Path("catalogs"),
        )
        self.assertEqual(set(buckets["untested_chat_candidates"]), set(chat_samples))
        self.assertEqual(set(buckets["deferred_non_chat"]), set(non_chat_samples))

    def test_proof5_discovery_lane_grouping_and_drain_cli_flags(self) -> None:
        # (a) 10 per_model discovered candidates collapse to ONE "<provider>:discovery" lane.
        now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
        eng = self._make_engine([now])
        base = _synth_slot(
            "synth_pm_base", "synth_per_model", _SYNTH_EP_A, "synth_pm_cataloged_chat"
        )
        ten_cands = [f"synth_pm_disc_chat_{i}" for i in range(10)]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_path = root / "provider_models_cache.json"
            ret_path = root / "models_retired.json"
            ret_path.write_text(json.dumps({"retired_models": []}), encoding="utf-8")
            save_provider_models_cache(
                cache_path,
                {
                    "version": 1,
                    "ttl_seconds": 86400,
                    "providers": {
                        f"synth_per_model|{_SYNTH_EP_A}": {
                            "provider": "synth_per_model",
                            "endpoint_url": _SYNTH_EP_A,
                            "reachable": True,
                            "discovered_models": ["synth_pm_cataloged_chat", *ten_cands],
                        }
                    },
                },
            )
            plan = build_drain_plan(
                eng,
                {"models": [base]},
                mode="calibrate",
                started_at_utc=now,
                ends_at_utc=now + timedelta(hours=4),
                provider_cache_path=cache_path,
                retired_models_path=ret_path,
                workspace_root=root,
            )
            disc_items = [
                r
                for r in (*plan["expiring_first_wave"], *plan["standard_cloud_wave"])
                if r.get("is_discovered_candidate")
            ]
            self.assertEqual(len(disc_items), 10)
            self.assertEqual({r["lane_key"] for r in disc_items}, {"synth_per_model:discovery"})
            workers = resolve_drain_worker_count(
                plan["expiring_first_wave"], plan["standard_cloud_wave"], plan["local_lanes"], None
            )
            self.assertEqual(workers, 2)

        # (b) CLI parser accepts --no-discovery and --max-parallel-lanes and handle_drain forwards.
        parser = build_unified_cli_parser()
        args = parser.parse_args(
            [
                "drain",
                "--mode",
                "calibrate",
                "--no-discovery",
                "--max-parallel-lanes",
                "2",
                "--dry-run",
            ]
        )
        self.assertTrue(args.no_discovery)
        self.assertEqual(args.max_parallel_lanes, 2)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["drain", "--max-parallel-lanes", "0", "--dry-run"])

        captured: dict[str, Any] = {}

        def spy_run_drain_session(_eng: Any, _models: Any, **kw: Any) -> dict[str, Any]:
            captured.update(kw)
            return {"status": "dry_run", "budget_plan": {}, "catalogs_mutated": False}

        with (
            patch(
                "adapters.quota_engine.drain.planner.run_drain_session",
                side_effect=spy_run_drain_session,
            ),
            patch("builtins.print"),
        ):
            rc = handle_drain(args, engine=eng, models_catalog={"models": []})
        self.assertEqual(rc, 0)
        self.assertIs(captured["include_discovered_candidates"], False)
        self.assertEqual(captured["max_parallel_lanes"], 2)


if __name__ == "__main__":
    unittest.main()
