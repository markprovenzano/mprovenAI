"""Behavioral runtime invariant (4) budget caps, neuron settling, and cooperative cutoff."""

from __future__ import annotations

import json
import tempfile
import threading
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.contracts import EnvSecretResolver, SecretResolverRegistry
from adapters.eval_parts.jobs import run_scheduled_jobs
from adapters.model_check_parts.gate_loop import run_drafter_checker_gate_loop
from adapters.quota_engine.classifier_rules import TOKENS_PER_NEURON
from adapters.quota_engine.drain.budget_ledger import SessionBudgetLedger
from adapters.quota_engine.drain.modes import _default_calibrate, build_default_drain_job_runner
from adapters.quota_engine.drain.outcomes import DrainOutcome
from adapters.quota_engine.drain.runner import execute_drain_waves
from adapters.runtime_invariants.drain_and_discovery_checks import _chat_or_verdict_http
from adapters.runtime_invariants.fixtures import (
    APPROVED_VERDICT_JSON,
    make_memory_engine,
    make_models_probe_response,
    make_ok_chat_response,
    synth_cloud_slot,
    synth_eval_runtime_catalogs,
)
from adapters.transport import HttpTransportResponse


def _verify_cooperative_cutoffs(models: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    jobs = [
        {
            "pass_index": 1,
            "tested_role": "drafter",
            "slot_id": "synth_drafter",
            "display_slot_id": "synth_drafter",
            "checker_slot_id": "synth_checker",
            "case": {
                "case_id": f"synth_j_{i}",
                "step_name": f"eval_synth_j_{i}",
                "prompt": "Return ready JSON.",
                "input_text": f"payload {i}",
                "checker_prompt": "Audit draft.",
                "suite_id": "synth_inv_suite",
                "domain": "synth",
                "split": "dev",
                "rubric": {"checks": []},
            },
        }
        for i in range(4)
    ]

    def _run_cut(extra_ctx: dict[str, Any], on_call: Any) -> list[dict[str, Any]]:
        def _http(_u: str, _h: Mapping[str, str], body: bytes, _t: int) -> HttpTransportResponse:
            req = json.loads(body.decode("utf-8"))
            msgs = json.dumps(req.get("messages") or [])
            is_chk = "AuditVerdict" in msgs or "plain_english_summary" in msgs
            if not is_chk:
                on_call()
            return make_ok_chat_response(APPROVED_VERDICT_JSON if is_chk else '{"status":"ready"}')

        ctx: dict[str, Any] = {
            "local_slot_set": set(),
            "models_catalog": models,
            "backends": {},
            "preferred_secret_backend": None,
            "trajectory_log_path": None,
            "gate_loop_runner": run_drafter_checker_gate_loop,
            "custom_gate_loop_runner": False,
            "shared_loop_kwargs": {
                "models_catalog": models,
                "http_transport": _http,
                "expect_audit_verdict": True,
            },
            **extra_ctx,
        }
        return run_scheduled_jobs(jobs, ctx=ctx, max_concurrency=1)

    stop_ev = threading.Event()
    runs_ev = _run_cut({"stop_event": stop_ev}, stop_ev.set)
    if len(runs_ev) != 1:
        errors.append(f"stop_event expected 1 trial before halt, ran {len(runs_ev)}")

    t0 = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)
    clock_box = [t0]

    def advance_past() -> None:
        clock_box[0] = t0 + timedelta(minutes=10)

    runs_dl = _run_cut(
        {"deadline_utc": t0 + timedelta(minutes=5), "clock": lambda: clock_box[0]}, advance_past
    )
    if len(runs_dl) != 1:
        errors.append(f"deadline_utc expected 1 trial before halt, ran {len(runs_dl)}")
    return errors


def _assert_neuron_drain_caps(
    work_metrics: Mapping[str, Any], cal_metrics: Mapping[str, Any], cal_seen: list[str]
) -> list[str]:
    errors: list[str] = []
    expected_work_jobs = 2
    if int(work_metrics.get("jobs_completed") or 0) != expected_work_jobs:
        errors.append(
            f"neuron-capped work drain expected exactly 2 calls (200 neurons), got {work_metrics!r}"
        )
    cal_jobs = int(cal_metrics.get("jobs_completed") or 0)
    cal_drafter_calls = cal_seen.count("synth-neuron-chat")
    cal_neurons_consumed = (cal_drafter_calls * 1000) // TOKENS_PER_NEURON
    max_neuron_cap = 200
    if cal_jobs < 1 or cal_jobs > expected_work_jobs:
        errors.append(
            f"neuron-capped calibrate drain expected 1..2 bounded waves (<= 200 neurons), "
            f"got {cal_metrics!r}"
        )
    if cal_drafter_calls < 1 or cal_neurons_consumed > max_neuron_cap:
        errors.append(
            f"neuron-capped calibrate drain overshot 200-neuron intra-sweep cap: "
            f"drafter_calls={cal_drafter_calls} (~{cal_neurons_consumed} neurons), "
            f"metrics={cal_metrics!r}"
        )
    if not {"synth-neuron-chat", "synth-omega-12b"}.issubset(set(cal_seen)):
        errors.append(f"neuron calibrate drain missed expected models: {cal_seen!r}")
    return errors


def _verify_end_to_end_drain_budget_caps(
    models: dict[str, Any], fast_secrets: dict[str, Any], fast_reg: SecretResolverRegistry
) -> list[str]:
    now = datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC)
    ends = now + timedelta(hours=2)
    neuron_drafter = synth_cloud_slot(
        "synth_neuron_dr",
        provider="synth_neurons",
        endpoint_url="https://synth-neurons.invalid/v1",
        upstream_model="synth-neuron-chat",
    )
    neuron_models = {"models": [neuron_drafter, models["models"][1]]}

    def probe_fn(_u: str, _h: Mapping[str, str], _t: int) -> HttpTransportResponse:
        return make_models_probe_response(("synth-neuron-chat", "synth-omega-12b"))

    neuron_item = {
        "slot_id": "synth_neuron_dr",
        "provider": "synth_neurons",
        "upstream_model": "synth-neuron-chat",
        "checker_slot_id": "synth_checker",
        "limit_scope": "account_wide",
        "lane_key": "synth_neurons",
        "remaining_requests": 10000,
        "limit_requests": 10000,
        "pacing_layer": "reset_proportional",
        "session_budget_cap": 200,
        "budget_scope_key": "account:synth_neurons",
        "window_metric": "neurons",
        "window_name": "daily_neurons",
        "window_scope": "account",
    }
    base_plan: dict[str, Any] = {
        "started_at_utc": now.isoformat().replace("+00:00", "Z"),
        "ends_at_utc": ends.isoformat().replace("+00:00", "Z"),
        "effective_stop_utc": ends.isoformat().replace("+00:00", "Z"),
        "wake_buffer_minutes": 0,
        "use_post_reset_budget": False,
        "max_cost_usd": 0.0,
        "max_consecutive_infra_errors_per_model": 2,
        "expiring_first_wave": [],
        "standard_cloud_wave": [neuron_item],
        "local_lanes": [],
    }
    work_seen: list[str] = []
    cal_seen: list[str] = []
    engine, store = make_memory_engine(now)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            work_runner = build_default_drain_job_runner(
                mode="work",
                models_catalog=neuron_models,
                http_transport=_chat_or_verdict_http(work_seen, prompt_tokens=600, comp_tokens=400),
                probe_transport=probe_fn,
                secrets_catalog=fast_secrets,
                secret_resolver=fast_reg,
                env_getter=lambda _k: None,
            )
            work_metrics = execute_drain_waves(
                engine,
                {**base_plan, "mode": "work"},
                {"session_id": "drain_synth_neuron_work", "status": "running"},
                job_runner=work_runner,
                clock=lambda: now,
                sleeper=lambda _s: None,
                max_iterations=5,
                max_parallel_lanes=1,
            )
            cal_runner = build_default_drain_job_runner(
                mode="calibrate",
                models_catalog=neuron_models,
                trajectory_log_path=Path(tmp) / "neuron_cal.jsonl",
                http_transport=_chat_or_verdict_http(cal_seen, prompt_tokens=600, comp_tokens=400),
                probe_transport=probe_fn,
                secrets_catalog=fast_secrets,
                secret_resolver=fast_reg,
                env_getter=lambda _k: None,
                **synth_eval_runtime_catalogs(),
            )
            cal_metrics = execute_drain_waves(
                engine,
                {**base_plan, "mode": "calibrate"},
                {"session_id": "drain_synth_neuron_cal", "status": "running"},
                job_runner=cal_runner,
                clock=lambda: now,
                sleeper=lambda _s: None,
                max_iterations=5,
                max_parallel_lanes=1,
                warehouse_projector=lambda: {"rows_ingested": 1},
            )
    finally:
        store.close()
    return _assert_neuron_drain_caps(work_metrics, cal_metrics, cal_seen)


def check_budget_caps_neuron_settling_and_cooperative_cutoff() -> list[str]:
    """Verify Invariant 4: SessionBudgetLedger caps, _default_calibrate budget, and cutoffs."""
    errors: list[str] = []
    req_ledger = SessionBudgetLedger()
    req_item = {
        "provider": "synth_per_model",
        "upstream_model": "synth_m1",
        "session_budget_cap": 2,
        "budget_scope_key": "model:synth_per_model:synth_m1",
        "window_metric": "requests",
    }
    for _ in range(2):
        req_ledger.reserve(req_item)
        req_ledger.settle(req_item, DrainOutcome.DONE, {"trials_recorded": 1})
    if req_ledger.remaining_budget(req_item) != 0 or req_ledger.is_open(req_item):
        errors.append("SessionBudgetLedger request cap overshot or remained open")

    drafter = synth_cloud_slot(
        "synth_drafter", provider="synth_per_model", upstream_model="synth-delta-7b"
    )
    checker = synth_cloud_slot(
        "synth_checker", provider="synth_router", upstream_model="synth-omega-12b"
    )
    models = {"models": [drafter, checker]}
    seen: list[str] = []

    def fake_probe(_u: str, _h: Mapping[str, str], _t: int) -> HttpTransportResponse:
        return make_models_probe_response(("synth-delta-7b", "synth-omega-12b"))

    fast_secrets = {
        "adapters": [
            {
                "id": "local_env",
                "preference_rank": 1,
                "status": "active",
                "allowed_environments": ["local"],
            }
        ]
    }
    fast_reg = SecretResolverRegistry([EnvSecretResolver(env_getter=lambda _k: None)])

    with tempfile.TemporaryDirectory() as tmp:
        cal_item = {
            "slot_id": "synth_drafter",
            "provider": "synth_per_model",
            "upstream_model": "synth-delta-7b",
            "checker_slot_id": "synth_checker",
            "remaining_session_budget": 2,
        }
        cal_res = _default_calibrate(
            cal_item,
            "synth_checker",
            models,
            None,
            Path(tmp) / "cal_traces.jsonl",
            runtime_opts={
                **synth_eval_runtime_catalogs(),
                "http_transport": _chat_or_verdict_http(seen, prompt_tokens=600, comp_tokens=400),
                "probe_transport": fake_probe,
                "secrets_catalog": fast_secrets,
                "secret_resolver": fast_reg,
                "env_getter": lambda _k: None,
            },
        )
    expected_trials = 2
    expected_tokens = 2000
    if int(cal_res.get("trials_recorded") or 0) != expected_trials:
        errors.append(
            f"_default_calibrate expected remaining_session_budget cap of 2, got {cal_res!r}"
        )
    if int(cal_res.get("total_tokens") or 0) != expected_tokens:
        errors.append(f"_default_calibrate expected 2000 fallback tokens, got {cal_res!r}")
    if not {"synth-delta-7b", "synth-omega-12b"}.issubset(set(seen)):
        errors.append(f"_default_calibrate missed expected drafter/checker in seen: {seen!r}")
    errors.extend(_verify_end_to_end_drain_budget_caps(models, fast_secrets, fast_reg))
    errors.extend(_verify_cooperative_cutoffs(models))
    return errors


__all__ = ["check_budget_caps_neuron_settling_and_cooperative_cutoff"]
