"""Behavioral runtime invariants (3) diversity fallback and (4) budgets/cooperative cutoff."""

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
from adapters.quota_engine.drain.budget_ledger import SessionBudgetLedger
from adapters.quota_engine.drain.modes import _default_calibrate, build_default_drain_job_runner
from adapters.quota_engine.drain.outcomes import DrainOutcome
from adapters.quota_engine.drain.planner import run_drain_session
from adapters.runtime_invariants.fixtures import (
    APPROVED_VERDICT_JSON,
    MINI_BENCHMARKS,
    make_memory_engine,
    make_models_probe_response,
    make_ok_chat_response,
    synth_cloud_slot,
    synth_local_slot,
    synth_secrets_catalog,
)
from adapters.secret_parts.bitwarden import BitwardenCommandResult, BitwardenSecretResolver
from adapters.transport import HttpTransportResponse


def _chat_or_verdict_http(seen_models: list[str]) -> Any:
    def _http(_u: str, _h: Mapping[str, str], body: bytes, _t: int) -> HttpTransportResponse:
        req = json.loads(body.decode("utf-8"))
        seen_models.append(str(req.get("model") or ""))
        msgs = json.dumps(req.get("messages") or [])
        txt = (
            APPROVED_VERDICT_JSON
            if ("AuditVerdict" in msgs or "plain_english_summary" in msgs)
            else '{"status":"ready","summary":"ok","next_action":"proceed"}'
        )
        return make_ok_chat_response(txt)

    return _http


def check_distinct_family_diversity_and_local_fallback() -> list[str]:
    """Verify Invariant 3: locked cloud falls back to distinct local pair; same-family blocks."""
    errors: list[str] = []
    now = datetime(2026, 12, 31, 22, 0, 0, tzinfo=UTC)
    engine, store = make_memory_engine(now)
    models = {
        "models": [
            synth_cloud_slot(
                "synth_cloud_locked",
                provider="synth_cloud_a",
                upstream_model="synth-org/synth-beta-70b",
                secret_ref="secret://bitwarden/workspace/synth_locked",
            ),
            synth_local_slot("synth_local_a", "synth-alpha:8b"),
            synth_local_slot("synth_local_b", "synth-gamma:14b"),
        ]
    }
    secrets_cat = synth_secrets_catalog()
    dummy_env = {"BW_SESSION": "dummy-locked-token"}.get
    locked_bw = BitwardenSecretResolver(
        command_runner=lambda _a: BitwardenCommandResult(0, json.dumps({"status": "locked"}), ""),
        session_getter=dummy_env,
    )
    reg = SecretResolverRegistry([locked_bw, EnvSecretResolver(env_getter=lambda _k: None)])
    seen_models: list[str] = []
    http_fn = _chat_or_verdict_http(seen_models)

    def fake_probe(url: str, _h: Mapping[str, str], _t: int) -> HttpTransportResponse:
        if "localhost" in url or "127.0.0.1" in url:
            return make_models_probe_response(("synth-alpha:8b", "synth-gamma:14b"))
        return HttpTransportResponse(503, '{"error":"offline"}', {}, 2)

    try:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "traces.jsonl"
            runner = build_default_drain_job_runner(
                mode="calibrate",
                models_catalog=models,
                trajectory_log_path=trace,
                benchmarks_catalog=MINI_BENCHMARKS,
                http_transport=http_fn,
                probe_transport=fake_probe,
                secret_resolver=reg,
                secrets_catalog=secrets_cat,
                env_getter=dummy_env,
            )
            summary = run_drain_session(
                engine,
                models,
                mode="calibrate",
                for_duration="2h",
                now=now,
                reports_dir=Path(tmp),
                job_runner=runner,
                sleeper=lambda _s: None,
                max_iterations=1,
                secret_resolver=reg,
                secrets_catalog=secrets_cat,
                env_getter=dummy_env,
                warm_local_models=(),
                warehouse_projector=lambda: {"rows_ingested": 1},
            )
            if summary.get("status") != "completed":
                errors.append(
                    f"local fallback drain status expected completed, got {summary.get('status')!r}"
                )
            if int((summary.get("metrics") or {}).get("jobs_completed") or 0) < 1:
                errors.append(f"local fallback drain completed 0 jobs: {summary.get('metrics')!r}")
            if trace.is_file() and "distinct_model_family_violation" in trace.read_text("utf-8"):
                errors.append(
                    "distinct_model_family_violation recorded for distinct local fallback"
                )
    finally:
        store.close()

    same_seen: list[str] = []
    same_models = {
        "models": [
            synth_local_slot("synth_local_a", "synth-alpha:8b"),
            synth_local_slot("synth_local_a2", "synth-alpha:14b"),
        ]
    }
    same_rep = run_drafter_checker_gate_loop(
        "Return compact status JSON.",
        "Same-family guard check.",
        drafter_slot_id="synth_local_a",
        checker_slot_id="synth_local_a2",
        models_catalog=same_models,
        expect_audit_verdict=True,
        http_transport=_chat_or_verdict_http(same_seen),
    )
    fids = (same_rep.get("gates") or {}).get("failure_ids") or []
    if (
        same_rep.get("agreement_status") != "blocked"
        or "distinct_model_family_violation" not in fids
    ):
        errors.append(f"same-family local pair was not blocked cleanly: {same_rep.get('gates')!r}")
    if "synth-alpha:14b" in same_seen:
        errors.append("same-family checker was invoked despite distinct_model_family_gate")
    return errors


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

    neu_ledger = SessionBudgetLedger()
    neu_item = {
        "provider": "synth_neurons",
        "upstream_model": "synth_n1",
        "window_metric": "neurons",
        "window_name": "daily_neurons",
        "session_budget_cap": 200,
        "budget_scope_key": "account:synth_neurons",
    }
    expected_neurons = 200
    for _ in range(2):
        neu_ledger.reserve(neu_item)
        neu_ledger.settle(neu_item, DrainOutcome.DONE, {"trials_recorded": 1, "total_tokens": 1000})
    if neu_ledger.used.get("account:synth_neurons") != expected_neurons or neu_ledger.is_open(
        neu_item
    ):
        errors.append(f"SessionBudgetLedger neuron settling drifted: used={neu_ledger.used!r}")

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
                "benchmarks_catalog": MINI_BENCHMARKS,
                "http_transport": _chat_or_verdict_http(seen),
                "probe_transport": fake_probe,
                "secrets_catalog": fast_secrets,
                "secret_resolver": fast_reg,
                "env_getter": lambda _k: None,
            },
        )
    expected_trials = 2
    if int(cal_res.get("trials_recorded") or 0) != expected_trials:
        errors.append(
            f"_default_calibrate expected remaining_session_budget cap of 2, got {cal_res!r}"
        )
    errors.extend(_verify_cooperative_cutoffs(models))
    return errors


__all__ = [
    "check_budget_caps_neuron_settling_and_cooperative_cutoff",
    "check_distinct_family_diversity_and_local_fallback",
]
