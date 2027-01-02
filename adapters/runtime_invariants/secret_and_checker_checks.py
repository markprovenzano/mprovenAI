"""Behavioral runtime invariants (1) secret-override propagation and (2) checker isolation."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from adapters.contracts import SecretResolverRegistry, SecretValue
from adapters.drain.execution.modes import build_default_drain_job_runner
from adapters.drain.execution.runner import execute_drain_waves
from adapters.eval_parts.faults.quarantine import slot_quarantine_state
from adapters.eval_parts.scoring.digest import summarize_sweep_results
from adapters.eval_parts.scoring.metrics import extract_run_metric
from adapters.model_check_parts.gate_loop import run_drafter_checker_gate_loop
from adapters.model_check_parts.runner import run_model_check
from adapters.onboarding_parts.slots import resolve_model_slot_profile
from adapters.runtime_invariants.fixtures import (
    MemorySecretResolver,
    make_memory_engine,
    make_models_probe_response,
    make_ok_chat_response,
    synth_cloud_slot,
    synth_local_slot,
)
from adapters.secret_parts.bitwarden import BitwardenCommandResult, BitwardenSecretResolver
from adapters.transport import GenericCatalogModelAdapter, HttpTransportResponse

_SYNTH_API_TOKEN = "".join(["synth-api-secret-", "9" * 16])
_SYNTH_ACCT_TOKEN = "".join(["synth-acct-secret-", "4" * 16])


def _verify_missing_endpoint_var_taxonomy() -> list[str]:
    slot = synth_cloud_slot(
        "synth_missing_var_slot",
        endpoint_url="https://api.synth.invalid/accounts/{account_id}/zones/{zone_id}/v1",
        secret_ref="secret://os_keyring/workspace/synth_api",
        endpoint_secret_vars={
            "account_id": "secret://os_keyring/workspace/synth_acct",
            "zone_id": "secret://os_keyring/workspace/synth_absent_zone",
        },
    )

    class _PartialResolver:
        adapter_id = "os_keyring"

        def supports_environment(self, _env: str) -> bool:
            return True

        def resolve(self, secret_ref: str, *, environment: str = "local") -> SecretValue:
            del environment
            if "synth_acct" in secret_ref:
                return SecretValue(_SYNTH_ACCT_TOKEN, ref=secret_ref)
            if "synth_api" in secret_ref:
                return SecretValue(_SYNTH_API_TOKEN, ref=secret_ref)
            raise KeyError(f"missing {secret_ref} while account={_SYNTH_ACCT_TOKEN}")

    errors: list[str] = []
    resolver: Any = _PartialResolver()
    rep = run_model_check(
        "synth_missing_var_slot",
        "Return ok.",
        models_catalog={"models": [slot]},
        secret_resolver=resolver,
        enable_fault_attribution=False,
    )
    if (
        rep.get("status") != "error"
        or (rep.get("error") or {}).get("failure_id") != "secret_unavailable"
    ):
        errors.append(f"run_model_check expected secret_unavailable, got {rep.get('error')!r}")
    if _SYNTH_ACCT_TOKEN in json.dumps(rep, default=str) or _SYNTH_API_TOKEN in json.dumps(
        rep, default=str
    ):
        errors.append("raw secret leaked in run_model_check error report")
    probe = GenericCatalogModelAdapter.for_catalog_models(
        {"models": [slot]}
    ).probe_endpoint_reachability(slot, secret_resolver=resolver)
    if probe.get("reachable") is not False or probe.get("failure_id") != "secret_unavailable":
        errors.append(f"probe expected secret_unavailable, got {probe.get('failure_id')!r}")
    if _SYNTH_ACCT_TOKEN in json.dumps(probe, default=str):
        errors.append("raw secret leaked in probe_endpoint_reachability error report")
    metric = extract_run_metric(
        {
            "pass_index": 1,
            "tested_role": "drafter",
            "slot_id": "synth_missing_var_slot",
            "display_slot_id": "synth_missing_var_slot",
            "checker_slot_id": "synth_checker",
            "case": {"case_id": "synth_c1", "step_name": "eval_synth_c1"},
        },
        {
            "status": "blocked",
            "agreement_status": "blocked",
            "drafter": rep,
            "mismatch_checker": None,
            "gates": {"passed": True},
            "metrics": {"total_latency_ms": 0},
            "rl_trajectory_record": {"reward_signal": -1.0},
        },
    )
    if metric.get("failure_reason") != "secret_unavailable":
        errors.append(
            f"extract_run_metric classified missing var as {metric.get('failure_reason')!r}"
        )
    return errors


def check_secret_override_propagation_and_error_taxonomy() -> list[str]:
    """Verify Invariant 1: os_keyring override propagation and secret_unavailable taxonomy."""
    errors: list[str] = []
    bw_calls: list[list[str]] = []

    def locked_bw_cmd(argv: Sequence[str]) -> BitwardenCommandResult:
        bw_calls.append(list(argv))
        return BitwardenCommandResult(0, json.dumps({"status": "locked"}), "")

    bw = BitwardenSecretResolver(
        command_runner=locked_bw_cmd, session_getter=lambda _k: "dummy-locked-token"
    )
    keyring = MemorySecretResolver(
        "os_keyring",
        {
            "secret://os_keyring/workspace/synth_api": _SYNTH_API_TOKEN,
            "secret://os_keyring/workspace/synth_acct": _SYNTH_ACCT_TOKEN,
        },
    )
    reg = SecretResolverRegistry([bw, keyring])
    slot = synth_cloud_slot(
        "synth_override_slot",
        endpoint_url="https://api.synth.invalid/accounts/{account_id}/v1",
        secret_ref="secret://bitwarden/workspace/synth_api",
        endpoint_secret_vars={"account_id": "secret://bitwarden/workspace/synth_acct"},
    )
    models = {"models": [slot]}
    override = "secret://os_keyring/workspace/synth_api"

    prof = resolve_model_slot_profile(models, "synth_override_slot", secret_ref_override=override)
    if (
        prof.get("secret_ref") != override
        or (prof.get("endpoint_secret_vars") or {}).get("account_id")
        != "secret://os_keyring/workspace/synth_acct"
    ):
        errors.append(
            "resolve_model_slot_profile missed propagating override to endpoint_secret_vars"
        )

    seen_probe_urls: list[str] = []

    def fake_probe(url: str, _h: Mapping[str, str], _t: int) -> HttpTransportResponse:
        seen_probe_urls.append(url)
        return make_models_probe_response(("synth-org/synth-beta-70b",))

    probe = GenericCatalogModelAdapter.for_catalog_models(models).probe_endpoint_reachability(
        slot, secret_resolver=reg, secret_ref_override=override, probe_transport=fake_probe
    )
    if not probe.get("reachable") or not any(_SYNTH_ACCT_TOKEN in u for u in seen_probe_urls):
        errors.append(f"probe_endpoint_reachability failed with os_keyring override: {probe!r}")
    if _SYNTH_ACCT_TOKEN in json.dumps(probe, default=str) or _SYNTH_API_TOKEN in json.dumps(
        probe, default=str
    ):
        errors.append("raw secret leaked in successful probe payload")

    def fake_http(url: str, _h: Mapping[str, str], _b: bytes, _t: int) -> HttpTransportResponse:
        if _SYNTH_ACCT_TOKEN not in url:
            return HttpTransportResponse(404, '{"error":"missing acct"}', {}, 2)
        return make_ok_chat_response('{"status":"ready"}')

    rep = run_model_check(
        "synth_override_slot",
        "Return ready.",
        models_catalog=models,
        secret_resolver=reg,
        secret_ref_override=override,
        http_transport=fake_http,
        enable_fault_attribution=False,
    )
    if rep.get("status") != "ok":
        errors.append(f"run_model_check failed under os_keyring override: {rep.get('error')!r}")
    if _SYNTH_ACCT_TOKEN in json.dumps(rep, default=str) or _SYNTH_API_TOKEN in json.dumps(
        rep, default=str
    ):
        errors.append("raw secret leaked in successful run_model_check report")
    if bw_calls:
        errors.append(f"locked Bitwarden was invoked {len(bw_calls)} time(s) under override")
    errors.extend(_verify_missing_endpoint_var_taxonomy())
    return errors


def check_checker_fault_isolation_and_anti_spin_loop() -> list[str]:
    """Verify Invariant 2: checker faults isolate drafter and halt cleanly without spinning."""
    errors: list[str] = []
    drafter = synth_local_slot("synth_local_drafter", "synth-alpha:8b")
    checker = synth_cloud_slot(
        "synth_cloud_checker",
        provider="synth_cloud_a",
        upstream_model="synth-org/synth-beta-70b",
    )
    models = {"models": [drafter, checker]}

    def fake_http(_u: str, _h: Mapping[str, str], body: bytes, _t: int) -> HttpTransportResponse:
        req = json.loads(body.decode("utf-8"))
        if str(req.get("model") or "") == "synth-alpha:8b":
            return make_ok_chat_response('{"status":"ready","summary":"ok"}')
        return HttpTransportResponse(503, '{"error":"checker overloaded"}', {}, 5)

    def fake_probe(url: str, _h: Mapping[str, str], _t: int) -> HttpTransportResponse:
        if "localhost" in url or "127.0.0.1" in url:
            return make_models_probe_response(("synth-alpha:8b",))
        return HttpTransportResponse(503, '{"error":"checker probe unavailable"}', {}, 2)

    loop_rep = run_drafter_checker_gate_loop(
        "Return compact status JSON.",
        "Synthetic checker fault check.",
        drafter_slot_id="synth_local_drafter",
        checker_slot_id="synth_cloud_checker",
        models_catalog=models,
        expect_audit_verdict=True,
        http_transport=fake_http,
        probe_transport=fake_probe,
    )
    traj = loop_rep.get("rl_trajectory_record") or {}
    if float(traj.get("reward_signal", -1.0)) == -1.0:
        errors.append("checker infra fault emitted -1.0 drafter reward")
    metric = extract_run_metric(
        {
            "pass_index": 1,
            "tested_role": "drafter",
            "slot_id": "synth_local_drafter",
            "display_slot_id": "synth_local_drafter",
            "checker_slot_id": "synth_cloud_checker",
            "case": {"case_id": "synth_c2", "step_name": "eval_synth_c2"},
        },
        loop_rep,
    )
    digest = summarize_sweep_results([metric])
    slot_bucket = (digest.get("by_slot") or {}).get("synth_local_drafter") or {}
    quarantined, _reason = slot_quarantine_state(slot_bucket, slot_id="synth_local_drafter")
    if (
        not metric.get("checker_infra")
        or int(slot_bucket.get("checker_fault_runs") or 0) != 1
        or quarantined
    ):
        errors.append(
            f"checker infra fault misattributed or quarantined drafter: "
            f"metric={metric!r} bucket={slot_bucket!r}"
        )

    t0 = datetime(2026, 12, 31, 22, 0, 0, tzinfo=UTC)
    ticks = {"n": 0}

    def advancing_clock() -> datetime:
        ticks["n"] += 1
        return t0 + timedelta(seconds=ticks["n"])

    engine, store = make_memory_engine(t0)
    try:
        runner = build_default_drain_job_runner(
            mode="work",
            models_catalog=models,
            http_transport=fake_http,
            probe_transport=fake_probe,
        )
        ends = t0 + timedelta(hours=2)
        plan: dict[str, Any] = {
            "mode": "work",
            "started_at_utc": t0.isoformat().replace("+00:00", "Z"),
            "ends_at_utc": ends.isoformat().replace("+00:00", "Z"),
            "effective_stop_utc": ends.isoformat().replace("+00:00", "Z"),
            "wake_buffer_minutes": 0,
            "use_post_reset_budget": False,
            "max_cost_usd": 0.0,
            "max_consecutive_infra_errors_per_model": 2,
            "expiring_first_wave": [],
            "standard_cloud_wave": [],
            "local_lanes": [
                {
                    "slot_id": "synth_local_drafter",
                    "provider": "local_gpu",
                    "upstream_model": "synth-alpha:8b",
                    "lane_key": "local_gpu",
                    "checker_slot_id": "synth_cloud_checker",
                }
            ],
        }
        metrics = execute_drain_waves(
            engine,
            plan,
            {"session_id": "drain_synth_inv2", "status": "running"},
            job_runner=runner,
            clock=advancing_clock,
            sleeper=lambda _s: None,
            max_iterations=None,
            max_parallel_lanes=1,
            warm_local_models=(),
        )
    finally:
        store.close()
    if metrics.get("infra_halted_models"):
        errors.append(
            f"healthy drafter added to infra_halted_models: {metrics['infra_halted_models']!r}"
        )
    max_expected_waves = 4
    if metrics.get("waves_executed", 0) > max_expected_waves or "local_gpu:synth-alpha:8b" not in (
        metrics.get("checker_skipped_models") or ()
    ):
        errors.append(f"time-bounded drain failed anti-spin-loop termination: {metrics!r}")
    return errors


__all__ = [
    "check_checker_fault_isolation_and_anti_spin_loop",
    "check_secret_override_propagation_and_error_taxonomy",
]
